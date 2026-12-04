#!/usr/bin/env python3
"""Rutina de correo de buyapp: lee INBOX con himalaya, parsea pedidos y hace
POST /api/ingest según CONTRACT.md v2.

Diseño: capa pura (parse_mail + build_messages) sin red ni subprocess, para
tests; capa live (himalaya/HTTP/cursor) solo se usa desde main().
Nunca escribe en Postgres; el token se lee del entorno y no se imprime.

Uso:
    python3 scripts/mail_routine.py --dry-run --account <cuenta> --limit 20
    MAIL_ACCOUNTS=c1,c2 INGEST_TOKEN=*** python3 scripts/mail_routine.py --budget 300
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
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email import message_from_bytes, policy
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
import math

API = os.environ.get("BUYAPP_API", "http://127.0.0.1:8510/api/ingest")
BATCH = 50
TIMEOUT = 30
STATE_DEFAULT = Path.home() / ".local/state/buyapp/routine_state.json"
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
    r"([A-Za-z0-9][A-Za-z0-9_\-]{5,19})\b", re.I)
ALNUM_TOK = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9_\-]{5,19}\b")
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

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
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_\-]*", tok):
        return ""                                    # {, }, ;, @, ., /… fuera
    if not any(c.isdigit() for c in tok):
        return ""                                    # sin dígitos: palabra suelta
    if ISO_DATE.fullmatch(tok):
        return ""                                    # fechas no son refs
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


def status_for(subject, body):
    t = (subject + "\n" + body).lower()
    if re.search(r"devoluci[oó]n completada|\bdevuelto", t):
        return "returned"
    if re.search(r"cancelad[oa]", t):
        return "cancelled"
    if re.search(r"entregado|has recibido tu pedido|has recibido el pedido|delivered", t):
        return "delivered"
    if re.search(r"en reparto|out for delivery|entrega hoy", t):
        return "out_for_delivery"
    if re.search(r"enviad[oa]|shipped|ha sido enviado|ha salido|on its way|en camino", t):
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
    # Orden inverso: "Nombre xN [| precio]" (cantidad tras el nombre).
    for m in ITEM_NAME_QTY_RE.finditer(body):
        name = _clean_name(m.group(1))
        if not name:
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
        return c
    except Exception:
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                try:
                    return str(part.get_content())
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


def run(account, folder, args, state, token, summary):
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
        pending.extend(msgs)
        new_max = max(new_max, eid)
        if args.dry_run:
            for m in pending:
                print(json.dumps(m, ensure_ascii=False))
            pending = []
        elif len(pending) >= BATCH:
            _flush(pending, token, summary)
            pending = []
    if pending and not args.dry_run:
        _flush(pending, token, summary)
    if not args.dry_run and not summary.get("post_fail"):
        acc["last_uid"] = new_max
    return summary


def _flush(msgs, token, summary):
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
    ap.add_argument("--state", default=str(STATE_DEFAULT))
    args = ap.parse_args(argv)
    token = os.environ.get("INGEST_TOKEN", "")
    if not token and not args.dry_run:
        print("INGEST_TOKEN no definido en el entorno", file=sys.stderr)
        return 2
    state = load_state(args.state)
    summary = {"read": 0, "candidates": 0, "actions": {}, "post_fail": False,
               "budget_stop": False, "reject_detail": [], "seen_restore_fail": 0,
               "rejects": Counter(), "t0": time.time()}
    for acct in args.account or DEFAULT_ACCOUNTS:
        run(acct, args.folder, args, state, token, summary)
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
