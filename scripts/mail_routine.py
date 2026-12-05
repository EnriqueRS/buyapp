#!/usr/bin/env python3
"""Rutina de correo de buyapp: lee INBOX con himalaya, parsea pedidos y hace
POST /api/ingest según CONTRACT.md v2.

Diseño: capa pura (parse_mail + build_messages) sin red ni subprocess, para
tests; capa live (himalaya/HTTP/cursor) solo se usa desde main().
Nunca escribe en Postgres; el token se lee del entorno y no se imprime.

Uso:
    python3 scripts/mail_routine.py --dry-run --account <cuenta> --limit 20
    MAIL_ACCOUNTS=c1,c2 INGEST_TOKEN=*** python3 scripts/mail_routine.py --budget 300
    python3 scripts/mail_routine.py --pending-list
    python3 scripts/mail_routine.py --pending-apply propuesta.json
    python3 scripts/mail_routine.py --pending-timeout
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email import message_from_bytes, policy
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
import math

API = os.environ.get("BUYAPP_API", "http://127.0.0.1:8510/api/ingest")
# base de la app para consultas de solo lectura de pedidos (N18c); derivada del
# ingest salvo que se fije BUYAPP_API_BASE.
ORDERS_BASE = os.environ.get(
    "BUYAPP_API_BASE",
    API.rsplit("/api/ingest", 1)[0] if API.endswith("/api/ingest") else API.rstrip("/"))
BATCH = 50
TIMEOUT = 30
STATE_DEFAULT = Path.home() / ".local/state/buyapp/routine_state.json"
# --- cola de espera LLM (differ): tienda+ref extraídas pero falta importe o
# artículos → el correo NO se postea todavía; Doveworker propone esos campos
# y --pending-apply valida y postea. Sin LLM no se pierde nada: el timeout
# (automático al inicio de cada run, o --pending-timeout) postea tal cual lo
# que supera 6 h; lo que lleva >24 h sin poder postearse cuenta como
# 'perdida' (rc≠0) y se mantiene en la cola — nunca se borra en silencio.
# Tope de 50 entradas en el enqueue (N10): al llenarse, la más vieja se
# postea tal cual; si el post falla se retira contándola 'perdida' (rc≠0).
# N11: los avisos de estado de envío/recogida/entrega NO se encolan aunque
# falte el importe (actualizan estado/seguimiento, no son pedidos nuevos);
# al cargar la cola se reevalúa el motivo: lo que ya no aplica se postea
# tal cual en ese mismo run y sale, contándolo en el resumen.
PENDING_DEFAULT = Path.home() / ".local/state/buyapp/pending.json"
PENDING_TTL = 24 * 3600
PENDING_MAX = 50
PENDING_LLM_TIMEOUT = 6 * 3600
PENDING_MAX_TRIES = 3
PENDING_TEXT_MAX = 20_000
# Cuentas de himalaya: fuera del repo (los nombres reales van en MAIL_ACCOUNTS,
# p. ej. en /docker/buyapp/.env que está en .gitignore). El default genérico no
# revela nada: Security 2026-12-04 pidió no filtrar el apellido del usuario.
def _default_accounts():
    accts = [a.strip() for a in os.environ.get("MAIL_ACCOUNTS", "").split(",")
             if a.strip()]
    return accts or ["personal", "work"]


DEFAULT_ACCOUNTS = _default_accounts()

# --- dominio → tienda (CONTRACT §5.1; ampliar solo con correos reales) ---
KNOWN = {
    "amazon.es": "amazon", "amazon.com": "amazon", "amazon.de": "amazon",
    "amazon.co.uk": "amazon",
    "aliexpress.com": "aliexpress", "aliexpress.es": "aliexpress",
    "shein.com": "shein", "shein.es": "shein", "sheinnotice.com": "shein",
    "temu.com": "temu",
    "ebay.es": "ebay", "ebay.com": "ebay", "mediamarkt.es": "mediamarkt",
    "pccomponentes.com": "pccomponentes", "fnac.es": "fnac",
    "elcorteingles.es": "elcorteingles", "carrefour.es": "carrefour",
    "decathlon.es": "decathlon", "ikea.com": "ikea", "ikea.es": "ikea",
    "zara.com": "zara",
}
JUNK_ROOTS = {"gmail", "googlemail", "google", "hotmail", "outlook", "yahoo",
              "icloud", "me", "protonmail", "proton", "youtube"}
# transportistas: un aviso suyo sin tienda+pedido claras se descarta (§5.2)
CARRIER_ROOTS = {"gls-spain", "gls-group", "gls", "correos", "correosexpress",
                 "ctt", "cttexpress", "sendcloud", "imile", "ups", "seur",
                 "mrw", "dhl", "inpost", "packlink", "ialogistics",
                 "amazonlogistics", "ecoscooting", "glovo", "4px", "yanwen",
                 "speedx", "celeritastransporte", "zeleris", "parcelpanel",
                 "sending", "paack", "tip-sa"}
MARKETING = re.compile(
    r"oferta|rebajas|dto\.?\s*\d|\d{1,3}\s?%|solo hoy|chollo|novedades|"
    r"carrito abandonado|vuelve a por|precio ha bajado|valora tu compra|"
    r"\bopina\b|\brating\b|\breview\b|cu[eé]ntanos|newsletter|suscri|"
    r"recomendado para ti|basado en tus compras|descuento exclusiv", re.I)
ACCOUNT_SIGNAL = re.compile(
    r"contrase[nñ]a|inicia sesi[oó]n|verifica tu identidad|nueva direcci[oó]n|"
    r"recuperaci[oó]n|c[oó]digo de verificaci[oó]n|two[- ]step|sign[- ]in", re.I)
# correos de valoración: se descartan SIEMPRE, aunque traigan ref en el asunto
OPINION_SUBJ = re.compile(
    r"valora tu compra|tu opini[oó]n|opina sobre|qu[eé] te ha parecido|c[uó]ntanos|"
    r"rate (?:your|this)|leave a review|how (?:was|is) your|d[eé]janos un comentario",
    re.I)
TX_BODY = re.compile(r"pedido|orders?\b|enviad|env[ií]o|shipping|entrega|"
                     r"tracking|seguimiento|confirmaci", re.I)
FACTURA = re.compile(r"\bfacturas?\b", re.I)

# refs: Amazon es el único patrón seguro conocido (CONTRACT §6.2)
REF_AMAZON = re.compile(r"\b\d{3}-\d{7}-\d{7}\b")
REF_KW = re.compile(
    r"(?:pedidos?\b|orders?\b|order\s*(?:id|number|#)|n[ºo°#]\s*(?:de\s+pedido)?"
    r"|num\.?\s*(?:de\s+)?pedido|referencia|ref\.?)[ \t:>#ºo]*"
    r"([A-Za-z0-9][A-Za-z0-9_\-/]{5,19})\b", re.I)
ALNUM_TOK = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9_\-/]{5,19}\b")
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DATE_RE = re.compile(r"\d{1,4}[-/]\d{1,2}[-/]\d{1,4}")   # fecha con barra o guiones (N17/N17b)

# --- extracción best-effort (no inventar: si no, campo ausente) ---
# Total: prioridad por PALABRA CLAVE (decisión del usuario: el importe
# PAGADO manda), no por posición en el correo. 'Total precios:' sin cifra no
# le gana a 'Total pagado: X': la ventana [^\d\n] no salta de línea y el rank
# (_total_rank) separa pagado(1) < importe/pedido(2) < simple(3) < carrito(4).
TOTAL_CAND_RE = re.compile(
    r"(total\s+pagado|total\s+a\s+pagar|gran\s+total|total\s+general|"
    r"importe\s+(?:total|pagado|a\s+pagar)|total\s+(?:del\s+)?pedid[oa]|"
    r"total\s+factura|total\s+carrito|subtotal|total\s+precios|total)"
    r"[^\d\n]{0,20}"
    r"(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{1,2})?)\s*(?:€|EUR|USD|\$)?", re.I)
ETA_RE = re.compile(
    r"(?:entrega|llegada)\s+(?:prevista|estimada|estimada el|aproximada)[^0-9\n]{0,24}"
    r"(\d{1,2}(?:[./-]\d{1,2}(?:[./-]\d{2,4})?)?|"
    r"(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|"
    r"noviembre|diciembre)\.?)", re.I)
MONTH_RE = re.compile(r"(?:entrega|llegada)[^.\n]{0,40}?(?:el\s+)?"
                      r"(\d{1,2})\s+de\s+(enero|febrero|marzo|abril|mayo|junio|"
                      r"julio|agosto|septiembre|octubre|noviembre|diciembre)", re.I)
CARRIER_RE = re.compile(r"(?:transportista|env[ií]o\s+(?:con|por)|carrier|"
                        r"agencia):?\s*([A-ZÁ-Ú][A-Za-zÁ-ú .&-]{2,30})", re.I)
TRACK_URL_RE = re.compile(r"https?://[^\s\"'<>]+")
TRACK_NUM_RE = re.compile(
    r"(?:n[úu]mero\s+de\s+(?:seguimiento|localizaci[oó]n)|tracking\s*(?:number|id)|"
    r"localizador)[:\s#]+([A-Za-z0-9\-]{6,40})", re.I)
# Artículos: "1 x Nombre" / "2 X Nombre" en línea (patrón común ES/EN).
# OJO (Security B1): nada de \s en anclas ^$ — con re.M permite saltar
# líneas y multiplica el coste por cada inicio de línea (cuadrático en
# documentos con miles de líneas vacías).
ITEM_LINE = re.compile(
    r"^[ \t]*(\d{1,2})[ \t]*[xX×][ \t]+([^\n|]{3,300}?)[ \t]*"
    r"(?:\|[^\n]*)?$", re.M)
ITEM_WITH_PRICE = re.compile(
    r"^[ \t]*(\d{1,2})[ \t]*[xX×][ \t]+(.{3,300}?)[ \t]*(?:-|\|)[ \t]*"
    r"(\d{1,3}(?:[.,]\d{3})*[.,]\d{2})[ \t]*(?:€|EUR|USD|\$)?[ \t]*$", re.M | re.I)
# Orden inverso (cantidad tras el nombre): casa 'Nombre xN' y 'Nombre xN | precio'
# (separador opcional '|' o '-'). El nombre queda limpio, sin 'xN' ni precio. El
# [ \t]+ previo evita falsos por 'x' dentro de una palabra.
ITEM_NAME_QTY_RE = re.compile(
    r"^[ \t]*(.{3,300}?)[ \t]+[xX×][ \t]*(\d{1,2})[ \t]*"
    r"(?:(?:\||-)[ \t]*(\d{1,3}(?:[.,]\d{3})*[.,]\d{2})(?:[ \t]*(?:€|EUR|USD|\$))?)?"
    r"[ \t]*$", re.M | re.I)
# Variante multi-línea (correo real de tienda de regalos): el precio va en la
# línea siguiente a 'Nombre xN' con '|' o solo: 'Nombre x1   | \n5.91 EUR'.
# Una sola línea de separación y la línea del precio debe contener SOLO la
# cifra (moneda opcional), así 'Total carrito: 5.91' nunca casa: no lleva
# 'xN' y no es una línea de precio a secas. Mismo criterio ReDoS (B1):
# anclas ^$ con [ \t], sin \s.
ITEM_NAME_QTY_NEXT_RE = re.compile(
    r"^[ \t]*(.{3,300}?)[ \t]+[xX×][ \t]*(\d{1,2})[ \t]*(?:\||-)?[ \t]*"
    r"\n[ \t]*(\d{1,3}(?:[.,]\d{3})*[.,]\d{2})[ \t]*(?:€|EUR|USD|\$)?[ \t]*$",
    re.M | re.I)

ES_MONTHS = {"enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5,
             "junio": 6, "julio": 7, "agosto": 8, "septiembre": 9,
             "octubre": 10, "noviembre": 11, "diciembre": 12}


# ---------------------------------------------------------------- parsing puro

def _raw_from(raw: bytes) -> str:
    """Valor CRUDO del header From (con folded lines) desde los bytes, sin
    depender del parser de email: policy='default' se INVENTA la dirección
    cuando el display-name trae '@' sin comillas (en 3.12 descarta el
    <addr> real; en 3.14 lo deja vacío). QA menor 4."""
    try:
        cut = raw.find(b"\n\n")
        head = (raw if cut == -1 else raw[:cut]).replace(b"\r\n", b"\n")
        val = None
        for ln in head.split(b"\n"):
            if val is None:
                if ln.lower().startswith(b"from:"):
                    val = ln[5:].strip()
            elif ln[:1] in (b" ", b"\t"):
                val += b" " + ln.strip()
            else:
                break
        return val.decode("utf-8", "replace") if val else ""
    except Exception:
        return ""


def _addr_of(frm: str) -> str:
    """Dirección real del From: parseaddr; si el header está mal formado
    (display-name con @ sin comillas) se toma el último bloque <...>, que es
    la dirección envelope según RFC (QA menor 4)."""
    a = parseaddr(frm)[1]
    if a:
        return a.lower()
    angles = re.findall(r"<\s*([^<>\s]+@[^<>\s]+)\s*>", frm)
    if angles:
        return angles[-1].lower()
    m = re.search(r"[\w.+-]+@([\w.\-]+)", frm)
    return f"x@{m.group(1)}".lower() if m else ""


def norm_amount(s):
    """Misma semántica que parse_money de la app (QA menor 3): el parser no
    debe mandar lo que /api/ingest va a rechazar. Ambiguos ('21.900',
    '1,234', '1.234'), no numéricos ('1e308'), no finitos o fuera del tope
    de numeric(10,2) → None. Devuelve float con 2 decimales."""
    s = str(s).strip().replace("\u00a0", "").replace(" ", "")
    s = re.sub(r"(?i)(€|eur|usd|\$)", "", s).strip()
    if not s or not re.fullmatch(r"-?[\d.,]*\d[\d.,]*", s):
        return None
    has_c, has_d = "," in s, "." in s
    if has_c and has_d:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        thou = "." if dec == "," else ","
        head, _, frac = s.rpartition(dec)
        groups = head.split(thou)
        if len(groups) > 1 and not (
            1 <= len(groups[0].lstrip("-")) <= 3
            and all(len(g) == 3 and g.isdigit() for g in groups[1:])
        ):
            return None
        if frac and (len(frac) > 2 or not frac.isdigit()):
            return None
        s = "".join(groups) + ("." + frac if frac else "")
    elif has_c:
        groups = s.split(",")
        if len(groups) == 2:
            if len(groups[1]) > 2:
                return None                      # "1,234": ambiguo
            s = groups[0] + "." + groups[1]
        elif not (1 <= len(groups[0].lstrip("-")) <= 3
                  and all(len(g) == 3 and g.isdigit() for g in groups[1:])):
            return None
        else:
            s = "".join(groups)
        if not re.fullmatch(r"-?\d*(\.\d*)?", s) or s in ("", "-", "."):
            return None
    elif has_d:
        groups = s.split(".")
        if len(groups) == 2 and len(groups[1]) > 2:
            return None                          # "21.900": ambiguo (QA3)
        if len(groups) > 2 and not (1 <= len(groups[0].lstrip("-")) <= 3
                                    and all(len(g) == 3 for g in groups[1:])):
            return None
        if len(groups) > 2:
            s = "".join(groups)
    try:
        v = float(Decimal(s).quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError):
        return None
    if not math.isfinite(v) or v <= 0 or abs(v) > 99_999_999.99:
        return None
    return round(v, 2)


def clean_ref(tok: str) -> str:
    tok = tok.strip().strip("-_/")
    if not (4 <= len(tok) <= 100):
        return ""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_\-/]*", tok):
        return ""                                    # {, }, ;, @, .… fuera; la / vale (N16)
    if not any(c.isdigit() for c in tok):
        return ""                                    # sin dígitos: palabra suelta
    if ISO_DATE.fullmatch(tok):
        return ""                                    # fechas no son refs
    if DATE_RE.fullmatch(tok):
        return ""                                    # 12/05/2026, 12-05-2026: fecha (N17/N17b)
    if re.fullmatch(r"\d+", tok) and len(tok) < 6:
        return ""                                    # "2026", "12345": fechas/años
    if re.fullmatch(r"\d[\d./\-]*", tok) and re.search(r"[./\-]", tok) \
            and len(tok) < 8:
        return ""                                    # "12-3", "2.500": medidas
    if re.search(r"(?:color-scheme|stylesheet|mediaquery|https?|www)", tok, re.I):
        return ""
    if sum(c.isdigit() for c in tok) < 2 and not re.search(r"[A-Za-z]", tok):
        return ""                                    # «2-3» etc.
    return tok


def corroborated(ref: str, subject: str, body: str) -> bool:
    """El token debe repetirse o estar junto a palabra de pedido (§6.2)."""
    if ref.lower() in subject.lower():
        return True
    if body.count(ref) >= 2:
        return True
    for m in re.finditer(re.escape(ref), body):
        around = body[max(0, m.start() - 60):m.end() + 60].lower()
        if re.search(r"pedidos?\b|orders?\b|referencia|n[ºo#]|ref\b", around):
            return True
    return False


def find_refs(store, subject, body):
    """(refs admisibles, nº total de refs distintas). Asunto y cuerpo se
    parsean POR SEPARADO (QA): concatenarlos con \\n permitía que el
    separador del patrón se comiera la primera palabra del cuerpo cuando el
    asunto terminaba en 'pedidos' — refs desplazadas o perdidas."""
    if store == "amazon":
        s_refs = list(dict.fromkeys(REF_AMAZON.findall(subject)))
        b_refs = list(dict.fromkeys(REF_AMAZON.findall(body)))
        all_refs = s_refs + [r for r in b_refs if r not in s_refs]
        return (s_refs or b_refs)[:2], len(all_refs)
    refs = []
    for txt in (subject, body):
        for m in REF_KW.finditer(txt):
            cand = clean_ref(m.group(1))
            if cand and cand not in refs and corroborated(cand, subject, body):
                refs.append(cand)
            if len(refs) >= 3:
                break
        if len(refs) >= 3:
            break
    if not refs:  # asunto con token corroborado por el cuerpo
        for tok in ALNUM_TOK.findall(subject):
            cand = clean_ref(tok)
            if cand and body.count(cand) >= 1 and (
                    re.search(r"pedidos?\b|orders?\b", subject, re.I)
                    or re.search(r"pedidos?\b|orders?\b", body, re.I)) \
                    and cand not in refs:
                refs.append(cand)
    return refs[:2], len(refs)


# N12: entrega prevista/futura NO es entrega hecha. Estas frases describen
# lo que va a pasar ('será entregado', 'entrega estimada', 'expected
# delivery', 'será enviado', …): se descuentan antes de casar los estados en
# pasado para que una confirmación de pedido no cuente como aviso de estado
# (si contaba, salía de la cola y nunca se le pedía el importe al respaldo).
# 'out for delivery' NO entra: ese sí es un aviso (rama propia).
FUTURE_DELIVERY_RE = re.compile(
    r"ser[aá] (?:entregad[oa]s?|enviad[oa]s?|recibid[oa]s?)|"
    r"sea (?:entregad[oa]s?|enviad[oa]s?|recibid[oa]s?)|"
    r"(?:va|van) a (?:ser )?(?:entregad[oa]s?|enviad[oa]s?|recibir)|"
    r"entregarse|entregar[aá](?:n|mos)?|llegar[aá](?:n|mos)?|"
    r"entrega (?:estimada|prevista|planificada)|"
    r"estimaci[oó]n de entrega|"
    r"estimated delivery|expected delivery|"
    r"expected to (?:arrive|be delivered|deliver)|"
    r"will (?:be |not )?deliver(?:ed|ing)?|"
    r"arriving|"
    r"scheduled to (?:arrive|deliver|ship)|"
    r"planned delivery", re.I)

# N13b (Security): negaciones en pasado. 'no se ha entregado', 'no ha sido
# entregado todavía', 'no entregado', 'sin entregar', 'pendiente de entrega'
# describen una entrega que NO se hizo; se descuentan antes de casar el pasado
# para que no se lean como 'delivered'. Regex separada de FUTURE_DELIVERY_RE
# (ésta la usa también _is_notice) para no alterar el criterio de encolado.
NEG_DELIVERY_RE = re.compile(
    r"\bno (?:se )?ha(?: sido)? entregad[oa]s?|"
    r"\bno (?:fue|ha sid(?:o|a)?|est[ao]|qued[óo]) entregad[oa]s?|"
    r"\bno entregad[oa]s?|"
    r"\bsin entregar(?:se)?|"
    r"\bpendiente de entrega", re.I)


def status_for(subject, body):
    t = (subject + "\n" + body).lower()
    if re.search(r"devoluci[oó]n completada|\bdevuelto", t):
        return "returned"
    if re.search(r"cancelad[oa]", t):
        return "cancelled"
    # N12: entrega prevista/futura descontada antes de casar pasado.
    # N13b: las negaciones en pasado también se descuentan (no son entrega
    # hecha) antes de casar el pasado.
    t_past = NEG_DELIVERY_RE.sub(" ", t)
    t_past = FUTURE_DELIVERY_RE.sub(" ", t_past)
    if re.search(r"entregado|has recibido tu pedido|has recibido el pedido|delivered", t_past):
        return "delivered"
    if re.search(r"en reparto|out for delivery|entrega hoy", t):
        return "out_for_delivery"
    if re.search(r"enviad[oa]|shipped|ha sido enviado|ha salido|on its way|en camino", t_past):
        return "shipped"
    if re.search(r"en preparaci[oó]n|preparando", t):
        return "preparing"
    if re.search(r"confirmad[oa]|hemos recibido tu pedido|gracias por tu (?:pedido|compra)"
                 r"|order (?:has been )?confirmed|thanks for your order", t):
        return "confirmed"
    return None


def extract_eta(body, mail_dt):
    """eta_date 'YYYY-MM-DD' best-effort; None si no hay fecha clara. Un dia
    de mes anterior a la fecha del correo se interpreta como año siguiente."""
    nm = MONTH_RE.search(body)
    if nm:
        try:
            day, mo = int(nm.group(1)), ES_MONTHS[nm.group(2).lower()]
            yr = mail_dt.year
            if (mo, day) < (mail_dt.month, mail_dt.day):
                yr += 1
            return f"{yr:04d}-{mo:02d}-{day:02d}"
        except (ValueError, KeyError):
            return None
    m = ETA_RE.search(body)
    if not m:
        return None
    parts = re.split(r"[./-]", m.group(1).strip())
    try:
        if len(parts) == 2:
            day, mo = int(parts[0]), int(parts[1])
            yr = mail_dt.year
            if (mo, day) < (mail_dt.month, mail_dt.day):
                yr += 1
        elif len(parts) == 3:
            day, mo = int(parts[0]), int(parts[1])
            yr = int(parts[2]) if len(parts[2]) == 4 else 2000 + int(parts[2])
        else:
            return None
        datetime(yr, mo, day)
        return f"{yr:04d}-{mo:02d}-{day:02d}"
    except ValueError:
        return None


def _total_rank(keyword):
    """Rango de la palabra clave de un total. El parser elige el de MENOR
    rango, no el primero que aparece: 1 = pagado explícito, 2 = importe total
    / total del pedido / factura, 3 = 'total' simple, 4 = carrito/subtotal/
    precios (último recurso)."""
    k = re.sub(r"\s+", " ", keyword.lower())
    if re.search(r"pagado|a\s+pagar|gran\s+total|general", k):
        return 1
    if re.search(r"importe|pedid|factura", k):
        return 2
    if re.search(r"carrito|subtotal|precios", k):
        return 4
    return 3


def _extract_total(body):
    """Total del pedido por prioridad de palabra clave: primero el importe
    PAGADO; si no, un 'total' simple; carrito/subtotal solo como último
    recurso. 'Total precios:' sin cifra no genera candidato (la ventana no
    salta de línea). None si no hay ninguna cifra válida."""
    best_rank, best_amt = None, None
    for m in TOTAL_CAND_RE.finditer(body):
        rank = _total_rank(m.group(1))
        amt = norm_amount(m.group(2))
        if amt is None:
            continue
        if best_rank is None or rank < best_rank:
            best_rank, best_amt = rank, amt
    return best_amt


def extract_items(store, body, subject=""):
    """Best-effort por tienda con fallback genérico; None si no hay confianza."""
    fn = {"amazon": _items_amazon}.get(store, _items_generic)
    try:
        items = fn(body, subject) if fn is _items_amazon else fn(body)
    except Exception:
        return None
    items = [i for i in items if i.get("name")]
    return items or None


def _items_amazon(body, subject=""):
    # Amazon: a veces "1 x Product"; en los emails reales el nombre va entre
    # comillas en el asunto («Enviado: "Producto X"»), con qty 1 implícita
    out = _items_generic(body)
    if out:
        return out
    m = re.search(r'[:\-]\s*[“"]([^”"]{4,180})[”"]', subject)
    if m:
        name = _clean_name(m.group(1))
        if name:
            return [{"name": name, "quantity": 1}]
    return []


def _clean_name(name):
    name = re.sub(r"<[^>]+>", " ", name)
    name = re.sub(r"\s+", " ", name).strip(" -–—:|,")
    if not (3 <= len(name) <= 500):
        return ""
    if re.search(r"[{};=<>]|https?://|www\.", name):
        return ""
    return name


def _items_generic(body):
    out = []
    for m in ITEM_WITH_PRICE.finditer(body):
        name = _clean_name(m.group(2))
        if not name:
            continue
        it = {"name": name, "quantity": max(1, int(m.group(1)))}
        price = norm_amount(m.group(3))
        if price:
            it["unit_price"] = price
        out.append(it)
    if out:
        return out[:20]
    # Orden inverso: "Nombre xN [| precio]" (cantidad tras el nombre). Primero
    # la variante con el precio en la línea siguiente (lleva precio); la de una
    # línea vería esa misma entrada sin precio, así que no la repite.
    rev_keys = set()
    for m in ITEM_NAME_QTY_NEXT_RE.finditer(body):
        name = _clean_name(m.group(1))
        if not name:
            continue
        qty = max(1, int(m.group(2)))
        rev_keys.add((name.casefold(), qty))
        it = {"name": name, "quantity": qty}
        price = norm_amount(m.group(3))
        if price:
            it["unit_price"] = price
        out.append(it)
    for m in ITEM_NAME_QTY_RE.finditer(body):
        name = _clean_name(m.group(1))
        if not name:
            continue
        if (name.casefold(), int(m.group(2))) in rev_keys:
            continue
        it = {"name": name, "quantity": max(1, int(m.group(2)))}
        if m.group(3):
            price = norm_amount(m.group(3))
            if price:
                it["unit_price"] = price
        out.append(it)
    if out:
        return out[:20]
    for m in ITEM_LINE.finditer(body):
        name = _clean_name(m.group(2))
        if not name:
            continue
        out.append({"name": name, "quantity": max(1, int(m.group(1)))})
    return out[:20]


def _sender(raw_from):
    s = re.sub(r"\s+", " ", str(raw_from or "")).strip()
    return s[:320] or None


def build_messages(raw: bytes):
    """bytes de correo → (lista de mensajes ingest, descarte|None)."""
    try:
        msg = message_from_bytes(raw, policy=policy.default)
    except Exception:
        return [], "parse_error"
    mid = str(msg.get("Message-ID", "")).strip()
    if not mid:
        return [], "no_message_id"
    if len(mid) > 100:
        mid = hashlib.sha256(mid.encode()).hexdigest()
    frm = str(msg.get("From", "") or "")
    # dominio: desde el header From CRUDO (policy=default deforma los mal
    # formados según versión — QA menor 4); sender visual: el decodificado
    dom_src = _raw_from(raw) or frm
    addr = _addr_of(dom_src)
    dom = addr.rsplit("@", 1)[-1] if "@" in addr else ""
    if not dom:
        return [], "no_from_domain"
    authres = str(msg.get("Authentication-Results", "") or "").lower()
    if "spf=fail" in authres or "dkim=fail" in authres:
        return [], "spf_dkim_fail"
    store, listed = None, False
    for suf, st in KNOWN.items():
        if dom == suf or dom.endswith("." + suf):
            store, listed = st, True
            break
    root = _root_domain(dom)
    if root in JUNK_ROOTS:
        return [], "not_a_store"
    subject = str(msg.get("Subject", "") or "").strip()[:300]
    body = _body_text(msg)
    text = subject + "\n" + body
    if not store:
        if root in CARRIER_ROOTS:
            # excepción: un aviso de transporte que trae un pedido de Amazon
            # identificable SÍ interesa (es de una tienda, no del transportista)
            if authres and REF_AMAZON.search(subject + "\n" + body):
                store = "amazon"
            else:
                return [], "carrier_notice"
        else:
            # §5.1: dominio NO listado solo se acepta con cabeceras de
            # autenticación visibles (Gmail siempre las pone en inbound);
            # sin ellas puede ser remitente falseado (QA menor 5)
            if not authres:
                return [], "no_auth"
            if not TX_BODY.search(text):
                return [], "not_transactional"
            store = root[:50] if root and root not in BANNED_NEWSTORE else None
            if store is None:
                return [], "not_a_store"
    # filtros de contenido (§5.2): sujeto manda; cuerpo solo si el asunto no es
    # explícitamente de pedido (los transaccionales llevan pies de marketing)
    strong_tx = re.search(r"pedidos?\b|orders?\b|enviad[oa]|entregad[oa]|shipped|delivered",
                          subject, re.I)
    if OPINION_SUBJ.search(subject):
        return [], "review"
    if MARKETING.search(subject) and not strong_tx:
        return [], "marketing"
    probe = text[:65536]   # señales de cuerpo: solo la primera ventana (B1)
    if not strong_tx and MARKETING.search(probe) \
            and not re.search(r"confirmaci|gracias por tu", probe, re.I):
        return [], "marketing"
    if ACCOUNT_SIGNAL.search(subject):
        return [], "account_notice"
    if FACTURA.search(subject) and not strong_tx:
        return [], "invoice"
    if "iniciar sesion" in subject.lower() or "seguridad" in subject.lower():
        return [], "account_notice"
    try:
        d = parsedate_to_datetime(str(msg.get("Date", "")))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
    except Exception:
        return [], "bad_date"
    refs, total_found = find_refs(store, subject, body)
    if not refs:
        return [], "no_order_ref"
    if total_found >= 3:
        return [], "digest"                   # lista de pedidos, no un correo de pedido
    status = status_for(subject, body)
    total = _extract_total(body)
    carrier = None
    mc = CARRIER_RE.search(body)
    if mc:
        carrier = mc.group(1).strip()[:100] or None
    tnum = None
    mn = TRACK_NUM_RE.search(body)
    if mn:
        tnum = mn.group(1)[:100]
    turl = None
    for u in TRACK_URL_RE.findall(body):
        if re.search(r"track|envio|seguimiento|shipment|delivery|order", u, re.I):
            turl = u[:2048]
            break
    items = extract_items(store, body, subject)
    eta = extract_eta(body, d)
    base = {"store": store, "subject": subject, "sender": _sender(frm),
            "received_at": d.isoformat()}
    if status:
        base["status"] = status
    if total is not None:
        base["total"] = total
    if carrier:
        base["carrier"] = carrier
    if tnum:
        base["tracking_number"] = tnum
    if turl:
        base["tracking_url"] = turl
    if items:
        base["items"] = items
    if eta:
        base["eta_date"] = eta
    multi = len(refs) > 1
    out = []
    for i, r in enumerate(refs):
        m = dict(base)
        m["order_ref"] = r
        m["message_id"] = mid + (f"#{i + 1}" if multi else "")
        out.append(m)
    return out, None


BANNED_NEWSTORE = {"paypal", "loteriasyapuestas", "octopusenergy", "myinvestor",
                   "endesa", "iberdrola", "naturgy", "vodafone", "movistar",
                   "orange", "digio", "policia"}


_TWO_PART_TLDS = {"co.uk", "com.br", "co.jp", "com.au", "co.in", "com.mx"}


def _root_domain(dom):
    """Registrable: la etiqueta previa al TLD (maneja 2, 3, 4+ niveles y
    TLDs compuestos). QA menor 2: antes 'x.e.tiffosi.com' devolvía 'e'."""
    parts = [p for p in dom.lower().split(".") if p]
    if len(parts) < 2:
        return dom
    if len(parts) >= 3 and ".".join(parts[-2:]) in _TWO_PART_TLDS:
        return parts[-3]
    return parts[-2]


def _all_pos(low: str, pat: str) -> list[int]:
    out, i = [], 0
    while True:
        j = low.find(pat, i)
        if j == -1:
            return out
        out.append(j)
        i = j + 1


def _strip_html(s: str) -> str:
    """Elimina bloques <style|script>…</…>, comentarios y etiquetas → '\\n' en
    pasada LINEAL estricta (Security B1: el regex `.*?</\\1>` con re.S era
    cuadrático con miles de <style> sin cerrar — medido >300 s para 1,2 MB).
    Todas las búsquedas (cierres, '>', '-->') usan índices precalculados con
    punteros monótonos: O(n) en el peor caso, sin backtracking."""
    low = s.lower()
    closes = {"style": _all_pos(low, "</style"), "script": _all_pos(low, "</script")}
    gts = _all_pos(low, ">")
    ends = _all_pos(low, "-->")
    ptr = {"style": 0, "script": 0, "gt": 0, "end": 0}
    out = []
    i, n = 0, len(s)

    def next_gt(after: int) -> int:
        p = ptr["gt"]
        while p < len(gts) and gts[p] <= after:
            p += 1
        ptr["gt"] = p
        return gts[p] if p < len(gts) else -1

    while i < n:
        if s[i] != "<":
            out.append(s[i])
            i += 1
            continue
        tag = None
        if low.startswith("<style", i):
            tag = "style"
        elif low.startswith("<script", i):
            tag = "script"
        if tag:
            cl = closes[tag]
            p = ptr[tag]
            while p < len(cl) and cl[p] < i:
                p += 1
            ptr[tag] = p
            if p < len(cl):                      # bloque cerrado: saltar entero
                j = next_gt(cl[p])
                i = j + 1 if j != -1 else n
                continue
            j = next_gt(i)                       # sin cierre: fuera solo el tag
            i = j + 1 if j != -1 else n
            out.append("\n")
            continue
        if low.startswith("<!--", i):
            p = ptr["end"]
            while p < len(ends) and ends[p] < i:
                p += 1
            ptr["end"] = p
            i = ends[p] + 3 if p < len(ends) else n
            continue
        j = next_gt(i)
        if j == -1:
            break
        out.append("\n")
        i = j + 1
    return "".join(out)


def _body_text(msg):
    """Texto del correo con <style>/<script> eliminados ANTES de despojar
    etiquetas (el prototipo dejaba el CSS como 'texto' y de ahí salían refs
    basura tipo 'ers-color-scheme'). Lineal: sin regex con backtracking y
    con tope de 400 KB (Security B1): ningún correo de pedido real pasa de
    ahí; lo que sobre es pie de newsletter que no aporta campos."""
    try:
        b = msg.get_body(preferencelist=("plain", "html"))
        if b is None:
            return ""
        c = b.get_content()
        if isinstance(c, str):
            if len(c) > 400_000:
                c = c[:400_000]
            if "<" in c:
                c = _unescape(_strip_html(c))
            # NBSP → espacio: los correos reales traen '5.91\xa0EUR' y los
            # patrones de importe/artículos usan [ \t].
            return c.replace("\xa0", " ")
    except Exception:
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                try:
                    return str(part.get_content()).replace("\xa0", " ")
                except Exception:
                    pass
    return ""


import html as _html_mod  # noqa: E402


def _unescape(s):
    return _html_mod.unescape(s)


def message_id_for(raw_mid: str) -> str:
    """Expuesta para tests: cabecera tal cual o SHA-256 si >100."""
    mid = str(raw_mid or "").strip()
    return hashlib.sha256(mid.encode()).hexdigest() if len(mid) > 100 else mid


# ------------------------------------------------------- cola de espera LLM

# N11: estados de aviso de envío/recogida/entrega. Estos correos actualizan
# estado/seguimiento, no son pedidos nuevos: se postean tal cual aunque
# falte el importe (cada aviso gastaba hasta 3 llamadas al LLM para acabar
# posteado sin campos). 'confirmed' NO está: esa SÍ es una confirmación de
# pedido y si le falta importe/artículos se encola.
NOTICE_STATUSES = frozenset({"shipped", "delivered", "out_for_delivery",
                             "preparing", "returned", "cancelled"})
# Asunto de aviso como respaldo cuando el parser no extrajo status ni
# tracking ("Paquete listo para recogida", "Se han recogido" no casan con
# status_for). Solo se consulta sin status: 'confirmed' manda siempre.
NOTICE_SUBJECT_RE = re.compile(
    r"enviad|env[ií]o|recog|entreg|reparto|devuelt|cancelad|reembols|"
    r"shipped|deliver|dispatch|tracking|seguimiento|paquete|collection|"
    r"pickup|parcel", re.I)


def _is_notice(msg):
    """True si el correo es un aviso de estado de envío/recogida/entrega
    (N11): status de envío, tracking/carrier extraídos, o asunto de aviso.
    status='confirmed' nunca es aviso (es una confirmación de pedido)."""
    st = msg.get("status")
    if st == "confirmed":
        return False
    if st in NOTICE_STATUSES:
        return True
    if msg.get("tracking_number") or msg.get("tracking_url") \
            or msg.get("carrier"):
        return True
    subj = str(msg.get("subject") or "")
    if FUTURE_DELIVERY_RE.search(subj):
        return False  # N12: entrega prevista no es aviso de entrega
    return bool(NOTICE_SUBJECT_RE.search(subj))


def defer_reason(msg):
    """Por qué un mensaje espera en la cola en vez de postearse: al parser
    determinista se le escapó el importe o los artículos (tienda y ref ya
    salieron). None si el mensaje está completo o es un aviso de envío
    (N11: el aviso actualiza estado/seguimiento, no es un pedido nuevo —
    se postea tal cual aunque falte el importe).

    · falta_importe: solo si NO es aviso y no se extrajo status/tracking
      (parece una confirmación de pedido).
    · falta_articulos: solo si hay total y no hay items.
    Nunca se inventa: lo que no se extrajo sigue vacío."""
    if msg.get("total") is None:
        return None if _is_notice(msg) else "falta_importe"
    if not msg.get("items"):
        return "falta_articulos"
    return None


def _parse_iso(s):
    try:
        return datetime.fromisoformat(str(s))
    except Exception:
        return None


def load_pending(path, now=None):
    """Cola actual TAL CUAL (N8: no se poda al cargar — una entrada vieja no
    puede desaparecer antes de que el timeout la postee o la cuente como
    'perdida'). Archivo roto o inexistente → []."""
    try:
        entries = json.loads(Path(path).read_text())
    except Exception:
        entries = []
    if not isinstance(entries, list):
        entries = []
    return entries


def save_pending(path, entries):
    """Escribe la cola atómica y en modo 600 (lleva texto de correos).
    Sin poda: el envejecimiento lo resuelve el timeout, no el borrado (N8)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(p)


def _queued_text(raw, subject):
    """Texto plano normalizado para la cola: asunto + cuerpo ya despojado de
    HTML, máx PENDING_TEXT_MAX (20 KB). El LLM propone sobre esto."""
    try:
        msg = message_from_bytes(raw, policy=policy.default)
    except Exception:
        return str(subject or "")[:PENDING_TEXT_MAX]
    try:
        body = _body_text(msg)
    except Exception:
        body = ""
    return (str(subject or "") + "\n" + body)[:PENDING_TEXT_MAX]


def enqueue_pending(entries, msg, reason, text, now=None, post_fn=None,
                    cap_stats=None, related=None):
    """Mete o refresca un correo en la cola. Si ya estaba, conserva queued_at
    e intentos (las 6 h corren desde la primera vez).

    Tope (N10): al superar PENDING_MAX la entrada más vieja se postea tal cual
    (post_fn, mismo camino de respaldo que el timeout, sin campos inventados);
    si el post OK sale de la cola (cap_stats['posteados']) y si falla también
    se retira pero cuenta como perdida (cap_stats['perdidas']) — nunca se
    descarta en silencio. run() pasa siempre post_fn y cap_stats; sin ellos
    (uso puro en tests) la más vieja se retira sin contar.

    related (N18): para una entrada 'faltan_datos', correos del buzón que sí
    traen importe/artículos ({message_id, subject, received_at, text}) para que
    el LLM rellene el pedido. None (default) no añade el campo."""
    ts = datetime.fromtimestamp(now if now is not None else time.time(),
                                tz=timezone.utc).isoformat()
    for e in entries:
        if e.get("message_id") == msg.get("message_id"):
            e.update(store=msg.get("store"), order_ref=msg.get("order_ref"),
                     status=msg.get("status"), subject=msg.get("subject"),
                     received_at=msg.get("received_at"),
                     text=text[:PENDING_TEXT_MAX], reason=reason, msg=msg)
            if related is not None:
                e["related"] = related
            return entries
    entry = {
        "message_id": msg.get("message_id"), "store": msg.get("store"),
        "order_ref": msg.get("order_ref"), "status": msg.get("status"),
        "subject": msg.get("subject"), "received_at": msg.get("received_at"),
        "text": text[:PENDING_TEXT_MAX], "queued_at": ts, "intentos": 0,
        "reason": reason, "msg": msg,
    }
    if related is not None:
        entry["related"] = related
    entries.append(entry)
    # tope PENDING_MAX en el enqueue (N8: load/save ya no podan; N10: el
    # descarte del tope nunca es silencioso)
    while len(entries) > PENDING_MAX:
        entries.sort(key=lambda e: str(e.get("queued_at") or ""))
        old = entries.pop(0)
        posted_ok, reason = False, None
        if post_fn is not None:
            msg = old.get("msg") or _msg_from_entry(old)
            if old.get("reason") == "faltan_datos":
                # N18b: reprocess evita el 'skipped: ya procesado' y sale con
                # 'unchanged' → se cuenta como posteado, no como perdida.
                msg = dict(msg, reprocess=True)
            res, perr = post_fn([dict(msg)])
            if perr is None:
                # N13: el descarte del tope solo es 'posteados' si el
                # servidor confirma el mensaje (created/updated/unchanged)
                posted_ok, _act, reason = _post_check(res, old.get("message_id"))
            else:
                reason = f"post falló: {perr}"
        if cap_stats is not None:
            cap_stats["posteados" if posted_ok else "perdidas"].append(
                old.get("message_id"))
            # N13: el motivo explícito solo si el llamador pasa 'motivos'
            if not posted_ok and isinstance(cap_stats.get("motivos"), list):
                cap_stats["motivos"].append(
                    f"{old.get('message_id')}: {reason or 'sin motivo'}")
    return entries


def _enqueue_faltan_datos(qentries, m, account, folder, since_iso, raw, eid,
                          token, summary):
    """N18: el mensaje se va a postear pero le falta importe o artículos (típico
    de un aviso de envío, que hoy postea con total None y dejaba el pedido
    incompleto para siempre). Además de postearlo, encola una entrada
    'faltan_datos' con los correos relacionados del buzón (related) para que el
    LLM rellene el pedido. El mismo pedido no genera dos entradas vivas a la
    vez. Si la búsqueda falla, entra sin related (no se pierde nada)."""
    ref = m.get("order_ref")
    if not ref:
        return
    for e in qentries:
        if e.get("store") == m.get("store") and e.get("order_ref") == ref:
            return  # el pedido ya tiene una entrada viva; no duplicar
    try:
        related = find_related(account, folder, since_iso, ref, exclude_id=eid)
    except Exception:
        related = None  # búsqueda fallida → la entrada entra sin 'related'
    cap = summary.setdefault("cap", {"posteados": [], "perdidas": [],
                                     "motivos": []})
    enqueue_pending(qentries, m, "faltan_datos",
                    _queued_text(raw, m.get("subject", "")),
                    post_fn=lambda ms: post_batch(token, ms),
                    cap_stats=cap, related=related)
    summary["deferred"]["faltan_datos"] += 1


def _valid_total(v):
    """Total de una propuesta LLM: numérico finito >0 y ≤99999999.99 (las
    mismas reglas que norm_amount/parse_money) o cadena normalizable.
    Enteros JSON enormes (10^400) → OverflowError de float() se captura y
    rechaza la propuesta (N9)."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        try:
            f = float(v)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(f) or f <= 0 or f > 99_999_999.99:
            return None
        return round(f, 2)
    if isinstance(v, str):
        return norm_amount(v)
    return None


def _valid_items(items):
    """Items de una propuesta LLM: ≤20, cada uno con name ≤300 no vacío,
    quantity entero 1-99 y price opcional válido (se mapea a unit_price)."""
    if not isinstance(items, list) or not items or len(items) > 20:
        return None
    out = []
    for it in items:
        if not isinstance(it, dict):
            return None
        name = it.get("name")
        if not isinstance(name, str) or not (1 <= len(name.strip()) <= 300):
            return None
        q = it.get("quantity")
        if isinstance(q, bool) or not isinstance(q, (int, float)):
            return None
        try:                       # quantity 10^400 → OverflowError (N9)
            if not float(q).is_integer() or not (1 <= int(q) <= 99):
                return None
        except (OverflowError, ValueError):
            return None
        d = {"name": name.strip(), "quantity": int(q)}
        if "price" in it or "unit_price" in it:
            p = _valid_total(it["price"] if "price" in it else it["unit_price"])
            if p is None:
                return None
            d["unit_price"] = p
        out.append(d)
    return out


def _msg_from_entry(e):
    """Mensaje postable mínimo si la entrada no guarda el msg completo."""
    m = {"store": e.get("store"), "order_ref": e.get("order_ref"),
         "message_id": e.get("message_id"),
         "received_at": e.get("received_at")}
    if e.get("subject"):
        m["subject"] = e["subject"]
    if e.get("status"):
        m["status"] = e["status"]
    return m


def validate_proposal(entry, prop):
    """(mensaje completado, error|None) para la propuesta LLM.

    Coherente = el message_id existe en la cola, trae al menos uno de
    total/items y todos los campos pasan las mismas reglas que el ingest
    (norm_amount, tope ±99999999.99, cotas de items). Lo que no cuadra →
    error: la entrada se queda en la cola y suma intento."""
    if not isinstance(prop, dict):
        return None, "propuesta no es un objeto JSON"
    mid = prop.get("message_id")
    if not isinstance(mid, str) or not mid or mid != entry.get("message_id"):
        return None, "message_id no existe en la cola"
    has_total, has_items = "total" in prop, "items" in prop
    if not has_total and not has_items:
        return None, "propuesta sin total ni items"
    total = items = None
    if has_total:
        total = _valid_total(prop.get("total"))
        if total is None:
            return None, "total inválido: numérico finito >0 y ≤99999999.99"
    if has_items:
        items = _valid_items(prop.get("items"))
        if items is None:
            return None, ("items inválidos: ≤20, name≤300, quantity 1-99, "
                          "price opcional válido")
    msg = dict(entry.get("msg") or _msg_from_entry(entry))
    if total is not None:
        msg["total"] = total
    if items is not None:
        msg["items"] = items
    return msg, None


def _timeout_pass(entries, now, post_fn):
    """(posteados, fallidos, perdidos, resto) — capa pura del timeout, la
    usan --pending-timeout y la ejecución automática al inicio de cada run
    (N8: el TTL nunca borra entradas en silencio).

    Entradas con más de PENDING_LLM_TIMEOUT (6 h) se postean tal cual:
      · el servidor confirma (created/updated/unchanged) → salen de la cola
        (posteados).
      · post falla y < 24 h → se mantienen para reintento (fallidos).
      · post falla y > 24 h → 'perdidos': se CUENTAN y se mantienen en la
        cola (rc≠0 en cada run hasta resolverlos); nunca se borran en
        silencio.
      · el servidor responde skipped/rejected o sin resultado para el
        mensaje (N13) → 'no_aplicados' (mid, motivo): se mantienen y se
        cuentan con su motivo; no se borran creyendo que se aplicó.
    Basura (no dict, sin message_id) → perdida contada y fuera: no se puede
    postear ni emparejar. queued_at ilegible → edad infinita: se intenta
    postear ya."""
    posted, failed, lost, blocked, rest = [], [], [], [], []
    for e in entries:
        if not isinstance(e, dict) or not e.get("message_id"):
            lost.append(e.get("message_id") if isinstance(e, dict) else None)
            continue
        q = _parse_iso(e.get("queued_at"))
        age = (now - q.timestamp()) if q is not None else float("inf")
        if age <= PENDING_LLM_TIMEOUT:
            rest.append(e)
            continue
        msg = e.get("msg") or _msg_from_entry(e)
        if e.get("reason") == "faltan_datos":
            # N18b: el aviso ya se posteó al ingestar; reenviarlo tal cual da
            # 'skipped: ya procesado' y atasca el timeout en blocked/rc=1. Con
            # reprocess el servidor devuelve 'unchanged' → ok → sale limpia.
            msg = dict(msg, reprocess=True)
        _res, perr = post_fn([dict(msg)])
        if perr:
            if age > PENDING_TTL:
                lost.append(e["message_id"])
            else:
                failed.append(e["message_id"])
            rest.append(e)
        else:
            ok, _act, reason = _post_check(_res, e["message_id"])
            if ok:
                posted.append(e["message_id"])
            else:
                blocked.append((e["message_id"], reason))
                rest.append(e)
    return posted, failed, lost, blocked, rest


def _reeval_pass(entries, post_fn):
    """(posteados, fallidos, resto, no_aplicados) — N11: reevalúa el motivo al cargar la cola.
    Las entradas que ya no cumplen el criterio de encolado (p. ej. se
    encolaron como falta_importe antes de las reglas de avisos o el parser
    ya extrajo sus campos) se postean tal cual en ese mismo run y
    se sacan: no hay que esperar 6 horas al timeout y no se pierden datos.
    Si el post falla → la entrada se mantiene (se reintenta; el timeout de
    6 h la postea tal cual) y se cuenta como 'fallido'. N13: si el post va
    bien pero el servidor no confirma (skipped/rejected/sin resultado), la
    entrada se mantiene, cuenta como 'no_aplicada' con su motivo y el run da
    rc≠0 — nunca sale en silencio. Basura sin message_id se deja al timeout.
    """
    posted, failed, rest, blocked = [], [], [], []
    for e in entries:
        if not isinstance(e, dict) or not e.get("message_id"):
            rest.append(e)
            continue
        if e.get("reason") == "faltan_datos":
            # N18: el aviso ya se posteó al entrar y la entrada espera a que el
            # LLM rellene los huecos (--pending-apply con reprocess). No se
            # re-postea en la reevaluación: sería un post duplicado.
            rest.append(e)
            continue
        msg = e.get("msg") or _msg_from_entry(e)
        if defer_reason(msg) is not None:
            rest.append(e)
            continue
        _res, perr = post_fn([dict(msg)])
        if perr:
            failed.append(e["message_id"])
            rest.append(e)
        else:
            ok, _act, reason = _post_check(_res, e["message_id"])
            if ok:
                posted.append(e["message_id"])
            else:
                blocked.append((e["message_id"], reason))
                rest.append(e)
    return posted, failed, rest, blocked


# ---------------------------------------------------------------- capa live

def himalaya_accounts():
    p = subprocess.run(["himalaya", "account", "list", "--output", "json"],
                       capture_output=True, text=True, timeout=30)
    try:
        return json.loads(p.stdout)
    except Exception:
        return {}


def list_ids(account, folder, since_iso):
    """[(id, ya_leido)] nuevos: envelope list filtrado por fecha y por cursor."""
    ids, page = [], 1
    while True:
        p = subprocess.run(
            ["himalaya", "envelope", "list", "-a", account, "--folder", folder,
             "--page-size", "500", "--page", str(page), "--output", "json",
             "after", since_iso],
            capture_output=True, text=True, timeout=120)
        try:
            arr = json.loads(p.stdout)
        except Exception:
            arr = []
        if not isinstance(arr, list):
            arr = []
        for e in arr:
            if not (isinstance(e, dict) and "id" in e):
                continue
            date_s = str(e.get("date", ""))[:10]
            if date_s and date_s < since_iso:
                continue
            flags = [str(f).lower() for f in (e.get("flags") or [])]
            ids.append((int(e["id"]), "seen" in flags))
        if len(arr) < 500:
            break
        page += 1
    seen, out = set(), []
    for i, s in sorted(ids):
        if i not in seen:
            seen.add(i)
            out.append((i, s))
    return out


def restore_unseen(account, folder, eid):
    """message export marca el correo como LEÍDO (himalaya 1.2 no tiene modo
    read-only; Security M1). Devolvemos el estado UNREAD a los que no lo
    estaban; best-effort (Security 2: el returncode MANDA — un rc!=0 es
    fallo real y debe contar en 'seen-sin-restaurar', no fingir éxito)."""
    try:
        p = subprocess.run(
            ["himalaya", "flag", "remove", "-a", account, "--folder", folder,
             str(eid), "seen"],
            capture_output=True, timeout=60)
        return p.returncode == 0
    except Exception:
        return False


def fetch_raw(account, folder, eid):
    p = subprocess.run(
        ["himalaya", "message", "export", "-a", account, "--folder", folder,
         "-F", str(eid)],
        capture_output=True, timeout=120)
    if p.returncode != 0 or not (50 <= len(p.stdout) <= 30_000_000):
        return None
    return p.stdout


# ------------------------------------------- related: huecos del buzón (N18)
# Un aviso de envío se postea con total None y el pedido queda incompleto para
# siempre si la confirmación (que sí trae importe/artículos) estaba fuera de la
# ventana o el parser no la entendió. Para que Doveworker pueda rellenarlo, la
# entrada 'faltan_datos' guarda los correos relacionados del buzón. Búsqueda y
# export son de solo lectura: listar no marca leídos y al export devolvemos el
# flag seen a los que no lo estaban (el export de himalaya marca como leído).

def _search_related_envelopes(account, folder, since_iso, order_ref,
                              page_size=100, max_pages=10):
    """Envelopes del buzón cuyo asunto o cuerpo contiene order_ref después de
    since_iso. himalaya envelope list (solo lectura). Subject y body se buscan
    por separado y se unen por id: el 'or' del query tendría ambigüedad de
    precedencia frente a 'after'. Nunca lanza: si una búsqueda falla devuelve
    lo encontrado hasta ese punto.

    Tope de páginas (N18b): un order_ref común (p. ej. un número corto) puede
    dar miles de resultados; se corta en max_pages páginas por campo y se
    devuelve todo lo encontrado hasta ahí, sin perder nada."""
    found, seen_ids = [], set()
    for field in ("subject", "body"):
        page = 1
        while page <= max_pages:
            p = subprocess.run(
                ["himalaya", "envelope", "list", "-a", account,
                 "--folder", folder, "--page-size", str(page_size),
                 "--page", str(page), "--output", "json",
                 field, order_ref, "and", "after", since_iso],
                capture_output=True, text=True, timeout=120)
            if p.returncode != 0:
                break
            try:
                envs = json.loads(p.stdout)
            except Exception:
                break
            if not isinstance(envs, list) or not envs:
                break
            for e in envs:
                if not isinstance(e, dict):
                    continue
                try:
                    eid = int(e.get("id"))
                except (TypeError, ValueError):
                    continue
                if eid in seen_ids:
                    continue
                seen_ids.add(eid)
                found.append(e)
            if len(envs) < page_size:
                break
            page += 1
    return found


def _related_from_raw(raw):
    """{message_id, subject, received_at, text} de un correo crudo para la
    entrada 'related'. None si no se puede parsear o no trae Message-ID."""
    try:
        msg = message_from_bytes(raw, policy=policy.default)
    except Exception:
        return None
    mid = str(msg.get("Message-ID", "") or "").strip()
    if not mid:
        return None
    subject = str(msg.get("Subject", "") or "").strip()[:300]
    body = _body_text(msg)
    try:
        received_at = parsedate_to_datetime(str(msg.get("Date", ""))).isoformat()
    except Exception:
        received_at = ""
    return {"message_id": message_id_for(mid), "subject": subject,
            "received_at": received_at,
            "text": (subject + "\n" + body)[:PENDING_TEXT_MAX]}


def find_related(account, folder, since_iso, order_ref, exclude_id=None,
                 limit=5):
    """Correos del buzón relacionados con order_ref (asunto o cuerpo lo
    contiene) para que el LLM rellene un pedido al que le falta importe o
    artículos. Solo lectura: exporta y devuelve el flag seen a los que no lo
    estaban. [{message_id, subject, received_at, text}] máx limit, sin
    duplicar. Si la búsqueda o un export falla devuelve lo encontrado hasta
    ese punto (la entrada se encola igualmente, no se pierde nada)."""
    if not order_ref:
        return []
    try:
        envelopes = _search_related_envelopes(account, folder, since_iso,
                                              order_ref)
    except Exception:
        return []
    related = []
    for env in envelopes:
        if len(related) >= limit:
            break
        try:
            eid = int(env.get("id"))
        except (TypeError, ValueError):
            continue
        if exclude_id is not None and eid == exclude_id:
            continue
        was_seen = any(str(f).lower() == "seen"
                       for f in (env.get("flags") or []))
        try:
            raw = fetch_raw(account, folder, eid)
        except Exception:
            raw = None
        if not was_seen:
            try:
                restore_unseen(account, folder, eid)
            except Exception:
                pass
        if raw is None:
            continue
        rel = _related_from_raw(raw)
        if rel:
            related.append(rel)
    return related


def load_state(path):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return {"accounts": {}, "rejects": []}


def save_state(path, state):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    tmp.replace(p)


def post_batch(token, msgs):
    body = json.dumps({"messages": msgs}).encode()
    for attempt in range(3):
        req = urllib.request.Request(API, data=body, method="POST", headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return json.loads(r.read().decode()), None
        except urllib.error.HTTPError as e:
            if e.code == 400:
                return None, "http400"
            if e.code not in (429, 500, 502, 503, 504):
                return None, f"http{e.code}"
            time.sleep(2 ** attempt * 2)
        except Exception:
            time.sleep(2 ** attempt * 2)
    return None, "network_fail"


# ------------------------------------------- completitud del pedido (N18c)
# Antes de encolar una entrada de hueco (falta_importe/falta_articulos/
# faltan_datos) se consulta la app en solo lectura para ver si el pedido ya
# tiene importe y artículos; si está completo no se encola (evita ruido). Si la
# consulta falla se encola igual (fail-safe: mejor una entrada de más que un
# pedido sin completar).

def _order_has_all(o):
    """True si el pedido tiene importe Y artículos (completo)."""
    if not isinstance(o, dict) or o.get("total") is None:
        return False
    items = o.get("items")
    if isinstance(items, list):
        return bool(items)
    ic = o.get("item_count")
    return ic is not None and int(ic) > 0


def _fetch_order_complete(base, store, order_ref, oid=None):
    """True = el pedido ya tiene importe y artículos; False = le falta algo o no
    existe; None = la consulta falló (fail-safe: encolar igual). Solo lectura:
    GET /api/orders/{oid} si hay id, si no GET /api/orders?store=&q= (sin token).
    """
    try:
        if oid is not None:
            with urllib.request.urlopen(f"{base}/api/orders/{int(oid)}",
                                        timeout=TIMEOUT) as r:
                return _order_has_all(json.loads(r.read().decode()))
        s = urllib.parse.quote(str(store))
        q = urllib.parse.quote(str(order_ref))
        with urllib.request.urlopen(f"{base}/api/orders?store={s}&q={q}",
                                    timeout=TIMEOUT) as r:
            data = json.loads(r.read().decode())
        orders = data.get("orders") if isinstance(data, dict) else None
        if not isinstance(orders, list):
            return None
        for o in orders:
            if isinstance(o, dict) and str(o.get("external_ref") or "") == order_ref:
                return _order_has_all(o)
        return False
    except urllib.error.HTTPError as e:
        return False if e.code == 404 else None
    except Exception:
        return None


def _resolve_completed(entries, check):
    """(resueltas, restantes) — N18c: al empezar el run, quita las entradas de
    hueco (falta_importe/falta_articulos/faltan_datos) cuyo pedido ya tiene
    importe y artículos. Nada de LLM; si la consulta falla o el pedido sigue
    incompleto, la entrada se queda tal cual. Solo quita (no postea)."""
    resolved, rest = [], []
    for e in entries:
        if not isinstance(e, dict) or not e.get("message_id"):
            rest.append(e)
            continue
        if e.get("reason") not in ("falta_importe", "falta_articulos",
                                   "faltan_datos"):
            rest.append(e)
            continue
        store, ref = e.get("store"), e.get("order_ref")
        if not store or not ref:
            rest.append(e)
            continue
        if check(store, ref) is True:
            resolved.append(e["message_id"])
        else:
            rest.append(e)
    return resolved, rest


def _post_check(res, mid):
    """(ok, action, motivo) — N13: el servidor confirma por mensaje.

    ok solo con 'created'/'updated'/'unchanged'. 'skipped'/'rejected' o una
    respuesta sin resultado para mid → motivo explícito y la entrada de la
    cola NO se borra: antes se daba por posteado con el transporte OK y los
    datos de la propuesta se perdían en silencio."""
    mid = str(mid)
    for r in (res or {}).get("results") or []:
        if str(r.get("message_id")) == mid:
            act = r.get("action") or "?"
            if act in ("created", "updated", "unchanged"):
                return True, act, None
            return False, act, f"{act}: {r.get('reason') or 'sin motivo'}"
    return False, "?", "respuesta del servidor sin resultado para el mensaje"


def run(account, folder, args, state, token, summary, qentries=None,
        check=None):
    """check (N18c): callable (store, order_ref, oid=None) -> True/False/None;
    True = pedido ya completo (no encolar). None/ausente = sin comprobación
    (fail-safe: se encola como siempre)."""
    acc = state["accounts"].setdefault(account, {})
    cursor = acc.get("last_uid")
    if cursor is None or args.fresh:
        since = (datetime.now(timezone.utc)
                 - timedelta(days=args.window_days)).date().isoformat()
        cursor = 0
    else:
        since = (datetime.now(timezone.utc)
                 - timedelta(days=min(args.window_days, 14))).date().isoformat()
    inbox = [t for t in list_ids(account, folder, since) if t[0] > cursor]
    new_max = cursor
    pending = []
    for eid, was_seen in inbox:
        if summary["read"] >= args.limit:
            break
        if time.time() - summary["t0"] > args.budget:
            summary["budget_stop"] = True
            break
        raw = fetch_raw(account, folder, eid)
        summary["read"] += 1
        if not was_seen and not restore_unseen(account, folder, eid):
            summary["seen_restore_fail"] += 1
        if raw is None:
            summary["rejects"]["export_fail"] += 1
            continue
        msgs, drop = build_messages(raw)
        if drop:
            summary["rejects"][drop] += 1
            continue
        summary["candidates"] += len(msgs)
        for m in msgs:
            # cola de espera: tienda+ref sí, pero falta importe o artículos
            # → no se postea todavía; el LLM (Doveworker) propone esos campos
            reason = defer_reason(m) if qentries is not None else None
            if reason:
                # N18c: no encolar una confirmación redundante si el pedido ya
                # tiene importe y artículos. None (consulta fallida) → se
                # encola igual (fail-safe).
                if qentries is not None and check is not None and \
                        check(m.get("store"), m.get("order_ref")) is True:
                    summary["completos"] = summary.get("completos", 0) + 1
                    continue
                # N13: 'motivos' guarda por qué cada descarte del tope no se
                # pudo confirmar por el servidor
                cap = summary.setdefault(
                    "cap", {"posteados": [], "perdidas": [], "motivos": []})
                enqueue_pending(qentries, m, reason,
                                _queued_text(raw, m.get("subject", "")),
                                post_fn=lambda ms: post_batch(token, ms),
                                cap_stats=cap)
                summary["deferred"][reason] += 1
            else:
                pending.append(m)
                # N18: se postea tal cual, pero si le falta importe o artículos
                # (típico de un aviso de envío, que hoy postea con total None)
                # se encola además una entrada 'faltan_datos' con los correos
                # relacionados del buzón para que el LLM rellene el pedido.
                # --dry-run (qentries None) no encola ni lanza búsquedas.
                if qentries is not None and (m.get("total") is None
                                             or not m.get("items")):
                    # N18c: no encolar si el pedido ya está completo (el aviso
                    # se postea igual, con su status/tracking). None → encolar.
                    if check is not None and \
                            check(m.get("store"), m.get("order_ref")) is True:
                        summary["completos"] = summary.get("completos", 0) + 1
                    else:
                        _enqueue_faltan_datos(qentries, m, account, folder,
                                              since, raw, eid, token, summary)
        new_max = max(new_max, eid)
        if args.dry_run:
            for m in pending:
                print(json.dumps(m, ensure_ascii=False))
            pending = []
        elif len(pending) >= BATCH:
            _flush(pending, token, summary,
                   reprocess=getattr(args, "reprocess", False))
            pending = []
    if pending and not args.dry_run:
        _flush(pending, token, summary,
               reprocess=getattr(args, "reprocess", False))
    if not args.dry_run and not summary.get("post_fail"):
        acc["last_uid"] = new_max
    return summary


def _flush(msgs, token, summary, reprocess=False):
    # N14b: con --reprocess cada mensaje se envía con reprocess:true para que
    # el ingest rellene huecos de pedidos ya creados en vez de responder
    # skipped. Los guards del servidor siguen: nulos no sobrescriben,
    # monotonía, y un mensaje jamás procesado se rechaza (no se crea).
    if reprocess:
        msgs = [dict(m, reprocess=True) for m in msgs]
    res, err = post_batch(token, msgs)
    if err:
        summary["post_fail"] = True
        summary["rejects"][f"post:{err}"] += 1
        return
    for r in res.get("results", []):
        act = r.get("action", "?")
        summary["actions"][act] = summary["actions"].get(act, 0) + 1
        if act == "rejected":
            state_rej = {"id": r.get("message_id"), "reason": r.get("reason")}
            summary["reject_detail"].append(state_rej)


def _post_queue(token, msg, mid):
    """(ok, motivo) — N13: postea un mensaje de la cola y comprueba el
    resultado por mensaje (no basta el transporte OK). Si el servidor
    responde 'skipped' (el mensaje ya se procesó en un ingest anterior),
    reintenta UNA vez con 'reprocess': true para rellenar huecos del pedido
    ya creado — las reglas del servidor siguen: nulos no sobrescriben,
    monotonía y piso de estados. 'rejected' u otros actions no se
    reintentan."""
    res, perr = post_batch(token, [dict(msg)])
    if perr:
        return False, f"post falló: {perr}"
    ok, act, reason = _post_check(res, mid)
    if ok or act != "skipped":
        return ok, reason
    res2, perr2 = post_batch(token, [dict(msg, reprocess=True)])
    if perr2:
        return False, f"reproceso falló: {perr2}"
    ok2, _act2, reason2 = _post_check(res2, mid)
    return ok2, reason2


def _cmd_pending_apply(prop_path, pending_path, token):
    """--pending-apply FICHERO: propuesta LLM {message_id,total?,items?}.
    Valida con las mismas reglas que el ingest; si es coherente postea el
    mensaje completado y saca la entrada. Si no cuadra, la entrada se queda
    y suma intento; a los PENDING_MAX_TRIES intentos se postea tal cual
    (nunca se pierde el correo). N13: el post se confirma por mensaje —
    'skipped' reintenta una vez con 'reprocess'; si el servidor no
    confirma, la entrada se mantiene (con la propuesta guardada) y rc≠0."""
    try:
        prop = json.loads(Path(prop_path).read_text())
    except Exception as e:
        print(f"propuesta ilegible: {e}", file=sys.stderr)
        return 1
    entries = load_pending(pending_path)
    mid = prop.get("message_id") if isinstance(prop, dict) else None
    entry = next((e for e in entries if e.get("message_id") == mid), None)
    if entry is None:
        print(f"message_id {mid!r} no está en la cola", file=sys.stderr)
        return 1
    msg, err = validate_proposal(entry, prop)
    if msg is None:
        entry["intentos"] = int(entry.get("intentos") or 0) + 1
        save_pending(pending_path, entries)
        if entry["intentos"] < PENDING_MAX_TRIES:
            print(f"rechazada: {err}; intento "
                  f"{entry['intentos']}/{PENDING_MAX_TRIES}", file=sys.stderr)
            return 1
        # 3 propuestas inválidas → se postea sin esos campos
        ok, reason = _post_queue(
            token, entry.get("msg") or _msg_from_entry(entry), mid)
        if not ok:
            # N13: el servidor no confirmó → la entrada se mantiene
            print(f"no aplicado {mid}: {reason} (entrada se mantiene)",
                  file=sys.stderr)
            return 1
        entries = [e for e in entries if e.get("message_id") != mid]
        save_pending(pending_path, entries)
        print(f"posted-sin-campos {mid} ({entry['intentos']} intentos fallidos)")
        return 0
    if entry.get("reason") == "faltan_datos":
        # N18: el pedido ya lo creó el post del aviso → reprocess rellena los
        # huecos del pedido existente (nulos no sobrescriben y la monotonía de
        # estados las marca el servidor, ya probado en N13/N14b)
        msg = dict(msg, reprocess=True)
    ok, reason = _post_queue(token, msg, mid)
    if not ok:
        # N13: el servidor no confirmó → la propuesta NO se pierde: se guarda
        # en la entrada, que se mantiene en la cola con rc≠0
        entry["msg"] = msg
        save_pending(pending_path, entries)
        print(f"no aplicado {mid}: {reason} (entrada se mantiene)",
              file=sys.stderr)
        return 1
    entries = [e for e in entries if e.get("message_id") != mid]
    save_pending(pending_path, entries)
    print(f"posted {mid}")
    return 0


def _cmd_pending_timeout(pending_path, token):
    """--pending-timeout: el mismo pase que el automático al inicio de cada
    run (N8). Entradas con más de PENDING_LLM_TIMEOUT (6 h) se postean tal
    cual; si fallan el post y superan PENDING_TTL (24 h) se cuentan como
    'perdidas' y rc≠0 — nunca se borran en silencio. N13: si el servidor no
    confirma (skipped/rejected/sin resultado) cuentan como 'no-aplicadas'
    con su motivo y rc≠0; la entrada se mantiene."""
    entries = load_pending(pending_path)
    posted, failed, lost, blocked, rest = _timeout_pass(
        entries, time.time(), lambda ms: post_batch(token, ms))
    if len(rest) != len(entries):
        save_pending(pending_path, rest)
    print(f"timeout: posteados={len(posted)} fallidos={len(failed)} "
          f"perdidas={len(lost)} no-aplicadas={len(blocked)}")
    for mid_, reason in blocked:
        print(f"no aplicado {mid_}: {reason}")
    return 0 if not failed and not lost and not blocked else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--account", action="append",
                    help="cuenta himalaya (repetible); por defecto la lista de "
                         "MAIL_ACCOUNTS (o 'personal,work' si no está definida)")
    ap.add_argument("--folder", default="INBOX")
    ap.add_argument("--dry-run", action="store_true",
                    help="no envía; imprime los mensajes que enviaría (JSON)")
    ap.add_argument("--limit", type=int, default=200,
                    help="máx. correos leídos por ejecución")
    ap.add_argument("--budget", type=float, default=300.0,
                    help="segundos máximos por ejecución")
    ap.add_argument("--window-days", type=int, default=7,
                    help="días hacia atrás a re-leer tras el cursor")
    ap.add_argument("--fresh", action="store_true",
                    help="ignora el cursor (relee 7 días; la app dira skipped)")
    ap.add_argument("--reprocess", action="store_true",
                    help="N14b: envía reprocess:true al ingest para rellenar "
                         "huecos de pedidos ya creados (úsalo con --fresh)")
    ap.add_argument("--state", default=str(STATE_DEFAULT))
    ap.add_argument("--no-defer", action="store_true",
                    help="posta directamente, sin la cola de espera LLM")
    ap.add_argument("--pending", default=os.environ.get("BUYAPP_PENDING",
                                                        str(PENDING_DEFAULT)),
                    help="fichero de la cola de espera (default ~/.local/state/"
                         "buyapp/pending.json)")
    ap.add_argument("--pending-list", action="store_true",
                    help="imprime la cola en JSON y sale")
    ap.add_argument("--pending-apply", metavar="FICHERO",
                    help="aplica una propuesta LLM {message_id,total?,items?}")
    ap.add_argument("--pending-timeout", action="store_true",
                    help="posta tal cual las entradas con más de 6 h y sale")
    args = ap.parse_args(argv)
    if args.pending_list:
        print(json.dumps(load_pending(args.pending),
                         ensure_ascii=False, indent=1))
        return 0
    if args.pending_apply or args.pending_timeout:
        token = os.environ.get("INGEST_TOKEN", "")
        if not token:
            print("INGEST_TOKEN no definido en el entorno", file=sys.stderr)
            return 2
        if args.pending_apply:
            return _cmd_pending_apply(args.pending_apply, args.pending, token)
        return _cmd_pending_timeout(args.pending, token)
    token = os.environ.get("INGEST_TOKEN", "")
    if not token and not args.dry_run:
        print("INGEST_TOKEN no definido en el entorno", file=sys.stderr)
        return 2
    state = load_state(args.state)
    summary = {"read": 0, "candidates": 0, "actions": {}, "post_fail": False,
               "budget_stop": False, "reject_detail": [], "seen_restore_fail": 0,
               "rejects": Counter(), "deferred": Counter(), "t0": time.time(),
               "completos": 0}
    defer_on = not args.dry_run and not args.no_defer
    # N18c: cache de completitud por (store, ref) — una consulta a la app por
    # pedido y run (no se repite).
    _complete_cache = {}

    def check_complete(store, order_ref, oid=None):
        key = (store, order_ref)
        if key not in _complete_cache:
            _complete_cache[key] = _fetch_order_complete(
                ORDERS_BASE, store, order_ref, oid)
        return _complete_cache[key]

    # N8: el timeout corre automático al inicio de cada run (nunca en
    # dry-run): entradas >6 h se postean tal cual; las que fallan el post y
    # superan 24 h cuentan como 'perdidas' (rc≠0), no se borran en silencio.
    qentries = None
    timeout_lost = 0
    timeout_blocked = 0
    reeval_blocked = 0
    if not args.dry_run:
        q0 = load_pending(args.pending)
        # N18c: al empezar el run, quita las entradas de pedidos que ya están
        # completos (nada de LLM); si la consulta falla o sigue incompleto, la
        # entrada se queda.
        resolved, q0 = _resolve_completed(q0, check_complete)
        if resolved:
            print(f"resueltas={len(resolved)} " + " ".join(resolved))
            save_pending(args.pending, q0)
        t_posted, t_failed, t_lost, t_blocked, qentries = _timeout_pass(
            q0, time.time(), lambda ms: post_batch(token, ms))
        # N11: reevalúa el motivo al cargar la cola — las entradas que ya no
        # necesitan la cola (avisos encolados antes de la regla, etc.) se
        # postean tal cual sin esperar 6 h al timeout.
        r_posted, r_failed, qentries, r_blocked = _reeval_pass(
            qentries, lambda ms: post_batch(token, ms))
        if len(qentries) != len(q0):
            save_pending(args.pending, qentries)
        if t_posted or t_failed or t_lost or t_blocked:
            print(f"timeout: posteados={len(t_posted)} fallidos={len(t_failed)} "
                  f"perdidas={len(t_lost)} no-aplicadas={len(t_blocked)}")
        for mid_, reason in t_blocked:
            print(f"no aplicado {mid_}: {reason}")
        if r_posted or r_failed or r_blocked:
            print(f"reeval: posteados={len(r_posted)} fallidos={len(r_failed)} "
                  f"no-aplicadas={len(r_blocked)}")
        for mid_, reason in r_blocked:
            print(f"no aplicado {mid_}: {reason}")
        timeout_lost = len(t_lost)
        timeout_blocked = len(t_blocked)
        reeval_blocked = len(r_blocked)
    for acct in args.account or DEFAULT_ACCOUNTS:
        run(acct, args.folder, args, state, token, summary,
            qentries if defer_on else None, check=check_complete)
    if defer_on and qentries is not None:
        save_pending(args.pending, qentries)
    if not args.dry_run:
        state["rejects"] = (state.get("rejects", [])
                            + summary["reject_detail"])[-200:]
        save_state(args.state, state)
    print(f"leídos={summary['read']} candidatos={summary['candidates']} "
          + " ".join(f"{k}={v}" for k, v in sorted(summary["actions"].items()))
          + (" BUDGET_STOP" if summary.get("budget_stop") else "")
          + (f" seen-sin-restaurar={summary['seen_restore_fail']}"
             if summary.get("seen_restore_fail") else "")
          + (" POST_FAIL(cursor no avanzó)" if summary.get("post_fail") else ""))
    if summary["rejects"]:
        print("descartes: " + ", ".join(
            f"{k}×{v}" for k, v in summary["rejects"].most_common()))
    for rd in summary["reject_detail"][:10]:
        print(f"rejected {rd['id']}: {rd['reason']}")
    if summary["deferred"]:
        print("en-cola: " + ", ".join(
            f"{k}×{v}" for k, v in sorted(summary["deferred"].items())))
    if summary.get("completos"):
        print(f"ya-completos={summary['completos']}")
    # N10: el tope de la cola nunca descarta en silencio — contador explícito.
    # N13: los descartes que el servidor no confirmó también cuentan y se
    # imprime su motivo.
    cap = summary.get("cap") or {"posteados": [], "perdidas": []}
    if cap["posteados"] or cap["perdidas"]:
        print(f"cap: posteados={len(cap['posteados'])} "
              f"perdidas={len(cap['perdidas'])}")
    for m in cap.get("motivos") or []:
        print(f"cap no aplicado {m}")
    return 1 if (timeout_lost or cap["perdidas"] or timeout_blocked
                 or reeval_blocked) else 0


if __name__ == "__main__":
    sys.exit(main())
