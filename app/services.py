"""Lógica de buyapp: ingest idempotente, upsert de pedidos, eventos y consultas."""
from __future__ import annotations

import calendar
import datetime as dt
import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

CANONICAL_STATUSES = (
    "confirmed", "preparing", "shipped", "out_for_delivery",
    "delivered", "cancelled", "returned",
)
ACTIVE_STATUSES = ("confirmed", "preparing", "shipped", "out_for_delivery")
TERMINAL_STATUSES = ("delivered", "cancelled", "returned")

MAX_PAGE = 10000  # coto de paginación (Security N6): evita overflow de OFFSET

# Máximo EXACTO representable en numeric(10,2): ±99999999.99. Fuera de ahí el
# INSERT desborda y el mensaje saldría con "error interno" (QA3 2026-12-04).
MONEY_MAX = Decimal("99999999.99")


def _money_out(d: Decimal) -> Decimal | None:
    return d if abs(d) <= MONEY_MAX else None


def clamp_page(page) -> int:
    """page ∈ [1, MAX_PAGE]; basura o desbordes caen a los extremos."""
    try:
        page = int(page)
    except (TypeError, ValueError):
        return 1
    return min(max(1, page), MAX_PAGE)

STATUS_LABELS = {
    "confirmed": "Confirmado",
    "preparing": "Preparando",
    "shipped": "Enviado",
    "out_for_delivery": "En reparto",
    "delivered": "Entregado",
    "cancelled": "Cancelado",
    "returned": "Devuelto",
}

# Orden del flujo para el guard de monotonía (QA 2026-12-04): un correo más
# antiguo que el último evento no puede retroceder el estado. cancelled y
# delivered comparten rango (llegar a "cancelado" desde en-tránsito es avance;
# "cancelado" → "entregado" exige un correo posterior). returned va tras
# delivered para permitir devolver un pedido entregado.
FLOW_RANK = {
    "confirmed": 1, "preparing": 2, "shipped": 3, "out_for_delivery": 4,
    "cancelled": 5, "delivered": 5, "returned": 6,
}

# Columnas de orders que puede tocar el ingest (nunca notes: es campo manual)
_MUTABLE = ("status", "currency", "total", "placed_at", "eta_date",
            "carrier", "tracking_number", "tracking_url", "title")

# Cotas de longitud (auditoría M2): excederse rechaza el mensaje / da 400
LIMITS = {
    "store": 50, "external_ref": 100, "subject": 300, "title": 200,
    "carrier": 100, "tracking_number": 100, "tracking_url": 2048,
    "notes": 2000, "note": 2000, "item_name": 500, "image_url": 2048,
    "sender": 320,
}


def _too_long(name: str, value) -> bool:
    return isinstance(value, str) and len(value) > LIMITS[name]


def first_over_limit(**fields) -> str | None:
    """Nombre del primer campo que excede su cota, o None."""
    for name, value in fields.items():
        if name in LIMITS and _too_long(name, value):
            return name
    return None


def parse_url(value) -> str | None:
    """Solo http/https (case-insensitive); cualquier otro esquema → None (audit A1)."""
    if value is None:
        return None
    s = str(value).strip()
    if s[:7].lower() == "http://" or s[:8].lower() == "https://":
        return s
    return None


def parse_dt(value: Any) -> dt.datetime | None:
    """ISO 8601 → datetime aware; None si no parsea."""
    if value is None or isinstance(value, dt.datetime):
        return value
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def parse_date(value: Any) -> dt.date | None:
    if value is None or isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value
    if isinstance(value, dt.datetime):
        return value.date()
    s = str(value).strip()
    if not s:
        return None
    try:
        return dt.date.fromisoformat(s[:10])
    except ValueError:
        return None


def parse_money(value: Any) -> Decimal | None:
    """Importes con punto o coma decimal (QA 2026-12-04).

    - "59,90" → 59.90 (coma como decimal cuando no hay punto y ≤2 dígitos)
    - "1.234,56" → 1234.56 y "1,234.56" → 1234.56 (el separador más a la
      derecha es el decimal; el otro agrupa de 3 en 3)
    - más de 2 decimales con separador único ("1,234", "12,3456", "1.234")
      o grupos de miles mal formados → None (ambiguo, no se adivina)
    - NaN/±Infinity (literales que json.loads acepta) → None (Security N7):
      NUMERIC NaN reventaba luego el encoder JSON de las listas (500 permanente)
    - |valor| > 99999999.99 (máximo de numeric(10,2)) → None (QA3): el INSERT
      desbordaba y el mensaje salía con "error interno"
    - enteros enormes (10^400) → None (N14, Security): math.isfinite lanzaba
      OverflowError al convertir el int a float y el mensaje reventaba
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            if not math.isfinite(value):
                return None
            return _money_out(Decimal(str(value)).quantize(Decimal("0.01")))
        except (OverflowError, InvalidOperation, ValueError):
            return None
    s = str(value).strip().replace("\u00a0", "").replace(" ", "")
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
            return None  # miles mal agrupados
        if frac and (len(frac) > 2 or not frac.isdigit()):
            return None  # "12,345.678": el decimal no puede tener 3 cifras
        s = "".join(groups) + ("." + frac if frac else "")
    elif has_c:
        groups = s.split(",")
        if len(groups) == 2:
            if len(groups[1]) > 2:
                return None  # "1,234": ambiguo (¿1.234 o mil doscientos?), no se adivina
            s = groups[0] + "." + groups[1]  # coma decimal (≤2 dígitos)
        elif not (1 <= len(groups[0].lstrip("-")) <= 3
                  and all(len(g) == 3 and g.isdigit() for g in groups[1:])):
            return None  # "1,23,456"
        else:
            s = "".join(groups)  # miles tipo "1,234,567"
        if not re.fullmatch(r"-?\d*(\.\d*)?", s) or s in ("", "-", "."):
            return None
    elif has_d:
        groups = s.split(".")
        if len(groups) == 2 and len(groups[1]) > 2:
            return None  # "1.234": ambiguo como miles, no se adivina
        if len(groups) > 2 and not (1 <= len(groups[0].lstrip("-")) <= 3
                                    and all(len(g) == 3 for g in groups[1:])):
            return None  # "12.345.67"
        if len(groups) > 2:
            s = "".join(groups)
    try:
        return _money_out(Decimal(s).quantize(Decimal("0.01")))
    except InvalidOperation:
        return None


def parse_currency(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip().upper()
    return s if len(s) == 3 and s.isalpha() else None


def norm_items(raw: Any) -> list[dict] | None:
    """Lista de artículos normalizada; None si no viene lista no vacía."""
    if not isinstance(raw, list) or not raw:
        return None
    items = []
    for it in raw:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        try:
            qty = int(it.get("quantity", 1))
        except (TypeError, ValueError):
            qty = 1
        items.append({
            "name": name,
            "quantity": qty if qty >= 1 else 1,
            "unit_price": parse_money(it.get("unit_price")),
            "image_url": parse_url(it.get("image_url")),
        })
    return items or None


def _result(message_id, order_id, action, reason=None):
    return {"message_id": message_id, "order_id": order_id,
            "action": action, "reason": reason}


def _insert_items(conn, order_id: int, items: list[dict]) -> None:
    for it in items:
        conn.execute(
            "INSERT INTO order_items (order_id, name, quantity, unit_price, image_url) "
            "VALUES (%s, %s, %s, %s, %s)",
            (order_id, it["name"], it["quantity"], it["unit_price"], it["image_url"]),
        )


def _current_items(conn, order_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT name, quantity, unit_price, image_url FROM order_items "
        "WHERE order_id = %s ORDER BY id", (order_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def _items_equal(stored: list[dict], new: list[dict]) -> bool:
    if len(stored) != len(new):
        return False
    for a, b in zip(stored, new):
        pa = None if a["unit_price"] is None else Decimal(a["unit_price"]).quantize(Decimal("0.01"))
        pb = b["unit_price"]
        if (a["name"], int(a["quantity"]), pa, a["image_url"]) != \
           (b["name"], b["quantity"], pb, b["image_url"]):
            return False
    return True


def process_message(conn, msg: dict) -> dict:
    """Procesa un mensaje del lote. Debe llamarse dentro de una transacción propia.

    Reglas (SPEC): idempotencia por message_id, upsert por (store, external_ref),
    nulos no sobrescriben, evento solo al cambiar estado (más el inicial),
    store+order_ref obligatorios.
    """
    if not isinstance(msg, dict):
        return _result(None, None, "rejected", "mensaje no es un objeto JSON")

    mid = str(msg["message_id"]).strip() if msg.get("message_id") else None
    store = str(msg.get("store") or "").strip().lower() or None
    ref = str(msg.get("order_ref") or "").strip() or None
    subject = str(msg["subject"]).strip() if msg.get("subject") else None
    # remitente: solo dato visual, no participa en validación ni autorización;
    # vacío tras el trim → NULL
    sender = (str(msg["sender"]).strip() or None) if msg.get("sender") else None
    received_at = parse_dt(msg.get("received_at"))

    # N13: 'reprocess': true (booleano) omite el guard de procesados y
    # reaplica el mensaje como actualización — para rellenar huecos (p.ej.
    # los artículos) de un pedido ya creado por un ingest anterior. El token
    # ya autoriza la escritura y las reglas de la rama de updates siguen:
    # nulos no sobrescriben, guard de monotonía y piso de estados. Sin
    # message_id, o con un message_id no procesado previamente, no hay nada
    # que reprocesar → rejected.
    reprocess = msg.get("reprocess") is True
    if reprocess and not mid:
        return _result(None, None, "rejected", "reprocess requiere message_id")
    if mid:
        prev = conn.execute(
            "SELECT order_id FROM processed_messages WHERE message_id = %s", (mid,)
        ).fetchone()
        if prev and not reprocess:
            return _result(mid, prev["order_id"], "skipped", "message_id ya procesado")
        if reprocess and not prev:
            return _result(mid, None, "rejected",
                           "reprocess: message_id no procesado previamente")

    if not store and not ref:
        return _result(mid, None, "rejected", "faltan store y order_ref")
    if not store:
        return _result(mid, None, "rejected", "falta store")
    if not ref:
        return _result(mid, None, "rejected", "falta order_ref")
    if received_at is None:
        # CONTRACT v1: received_at obligatorio — sin fecha no se puede aplicar el
        # guard de monotonía (QA 2026-12-04). Rechazo sin marcar como procesado.
        return _result(mid, None, "rejected", "falta received_at")

    status = str(msg["status"]).strip().lower() if msg.get("status") else None
    if status is not None and status not in CANONICAL_STATUSES:
        return _result(mid, None, "rejected", f"estado no válido: {status}")

    # cotas de longitud (audit M2): el primer campo largo rechaza el mensaje
    raw_items = msg.get("items") if isinstance(msg.get("items"), list) else []
    over = first_over_limit(
        store=store, external_ref=ref, subject=subject, sender=sender,
        title=str(msg["title"]) if msg.get("title") is not None else None,
        carrier=str(msg["carrier"]) if msg.get("carrier") is not None else None,
        tracking_number=(str(msg["tracking_number"]) if msg.get("tracking_number") is not None else None),
        tracking_url=(str(msg["tracking_url"]) if msg.get("tracking_url") is not None else None),
    )
    if over is None:
        for it in raw_items:
            if isinstance(it, dict):
                over = first_over_limit(
                    item_name=str(it["name"]) if it.get("name") is not None else None,
                    image_url=str(it["image_url"]) if it.get("image_url") is not None else None,
                )
                if over:
                    break
    if over:
        return _result(mid, None, "rejected",
                       f"campo demasiado largo: {over} (máx {LIMITS[over]})")

    new_vals: dict[str, Any] = {
        "status": status,
        "currency": parse_currency(msg.get("currency")),
        "total": parse_money(msg.get("total")),
        "placed_at": parse_dt(msg.get("placed_at")),
        "eta_date": parse_date(msg.get("eta_date")),
        "carrier": (str(msg["carrier"]).strip() or None) if msg.get("carrier") else None,
        "tracking_number": (str(msg["tracking_number"]).strip() or None) if msg.get("tracking_number") else None,
        "tracking_url": parse_url(msg.get("tracking_url")),
        "title": (str(msg["title"]).strip() or None) if msg.get("title") else None,
    }
    items = norm_items(msg.get("items"))

    cur = conn.execute(
        "SELECT * FROM orders WHERE store = %s AND external_ref = %s",
        (store, ref),
    ).fetchone()

    if cur is None:
        cols, vals = [], {}
        for col in _MUTABLE:
            v = new_vals[col]
            if col == "status" and v is None:
                continue  # DEFAULT 'confirmed'
            if v is not None:
                cols.append(col)
                vals[col] = v
        if cols:
            ph = ", ".join(f"%({c})s" for c in cols)
            sql = (f"INSERT INTO orders (store, external_ref, {', '.join(cols)}) "
                   f"VALUES (%(store)s, %(ref)s, {ph}) RETURNING id")
        else:
            sql = ("INSERT INTO orders (store, external_ref) "
                   "VALUES (%(store)s, %(ref)s) RETURNING id")
        ins = conn.execute(sql, {**vals, "store": store, "ref": ref}).fetchone()
        oid = ins["id"]
        eff_status = new_vals["status"] or "confirmed"
        conn.execute(
            "INSERT INTO order_events (order_id, status, occurred_at, source) "
            "VALUES (%s, %s, COALESCE(%s, now()), 'email')",
            (oid, eff_status, received_at),
        )
        if items:
            _insert_items(conn, oid, items)
        action = "created"
    else:
        oid = cur["id"]
        # Guard de monotonía (QA 2026-12-04): correos más antiguos que el último
        # evento no cambian el estado ni reescriben campos ya rellenos; solo
        # rellenan huecos. Un retroceso en el flujo exige además un correo
        # posterior al último evento.
        last_ev = conn.execute(
            "SELECT max(occurred_at) AS m FROM order_events WHERE order_id = %s",
            (oid,)).fetchone()["m"]
        msg_time = received_at
        stale = last_ev is not None and msg_time < last_ev
        new_status = new_vals["status"]
        if new_status is not None and new_status == cur["status"]:
            new_status = None
        if new_status is not None and last_ev is not None:
            if stale:
                new_status = None
            elif (cur["status"] in TERMINAL_STATUSES
                  and new_status != "returned"):
                new_status = None  # piso terminal (QA 2026-12-04): desde
                # delivered/cancelled/returned solo se acepta returned, ni con fecha futura
            elif (FLOW_RANK[new_status] < FLOW_RANK[cur["status"]]
                  and msg_time <= last_ev):
                new_status = None
        sets, vals = [], {}
        for col in _MUTABLE:
            v = new_status if col == "status" else new_vals[col]
            if v is None:
                continue  # nulos no sobrescriben
            old = cur[col]
            if stale and old is not None and col != "status":
                continue  # correo antiguo: solo rellenar campos vacíos
            if col == "total" and old is not None:
                old = Decimal(old).quantize(Decimal("0.01"))
            if v == old:
                continue
            sets.append(f"{col} = %(v_{col})s")
            vals[f"v_{col}"] = v
        status_changed = new_status is not None
        items_changed = False
        if items is not None:
            current = _current_items(conn, oid)
            if current and stale:
                pass  # correo antiguo: no reemplaza artículos ya guardados
            elif not _items_equal(current, items):
                items_changed = True
                conn.execute("DELETE FROM order_items WHERE order_id = %s", (oid,))
                _insert_items(conn, oid, items)
        if sets:
            conn.execute(
                f"UPDATE orders SET {', '.join(sets)} WHERE id = %(oid)s",
                {**vals, "oid": oid},
            )
        if status_changed:
            conn.execute(
                "INSERT INTO order_events (order_id, status, occurred_at, source) "
                "VALUES (%s, %s, COALESCE(%s, now()), 'email')",
                (oid, new_vals["status"], received_at),
            )
        action = "updated" if (sets or status_changed or items_changed) else "unchanged"

    if mid:
        conn.execute(
            "INSERT INTO processed_messages (message_id, order_id, store, subject, "
            "sender, received_at) VALUES (%s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (message_id) DO NOTHING",
            (mid, oid, store, subject, sender, received_at),
        )
    return _result(mid, oid, action)


def query_orders(conn, status=None, store=None, q=None, limit=None,
                 date_from=None, date_to=None, page=None):
    """Lista de pedidos + item_count + delivered_at (último evento delivered).

    Dos modos:
    - Normal (sin from/to/page): orden del SPEC de portada — activos por eta asc
      (sin eta al final), luego updated_at desc; `limit` por defecto 300.
    - Histórico (con page, from o to): placed_at DESC con nulos al final,
      `limit` por defecto 50; devuelve además el total de filas.
    El rango de fechas es inclusivo sobre la fecha de placed_at en Europe/Madrid.
    Devuelve (filas, total|None).
    """
    paginated = page is not None or date_from is not None or date_to is not None
    per = limit or (50 if paginated else 300)
    per = max(1, min(per, 500))
    where, params = [], {}
    if status:
        where.append("o.status = %(status)s")
        params["status"] = status
    if store:
        where.append("o.store = %(store)s")
        params["store"] = store.lower()
    if q:
        params["q"] = f"%{q}%"
        where.append(
            "(o.external_ref ILIKE %(q)s OR o.title ILIKE %(q)s OR o.store ILIKE %(q)s "
            "OR EXISTS (SELECT 1 FROM order_items oi WHERE oi.order_id = o.id "
            "AND oi.name ILIKE %(q)s))"
        )
    if date_from:
        where.append("((o.placed_at AT TIME ZONE %(tz)s)::date) >= %(dfrom)s")
        params["dfrom"] = date_from
    if date_to:
        where.append("((o.placed_at AT TIME ZONE %(tz)s)::date) <= %(dto)s")
        params["dto"] = date_to
    params["tz"] = "Europe/Madrid"
    wsql = ("WHERE " + " AND ".join(where) + " ") if where else ""

    if paginated:
        total = conn.execute(
            f"SELECT count(*) AS c FROM orders o {wsql}", params,
        ).fetchone()["c"]
        page = clamp_page(page or 1)
        offset = (page - 1) * per
        rows = conn.execute(
            "SELECT o.*, "
            "(SELECT count(*) FROM order_items oi WHERE oi.order_id = o.id) AS item_count, "
            "(SELECT max(e.occurred_at) FROM order_events e "
            " WHERE e.order_id = o.id AND e.status = 'delivered') AS delivered_at "
            f"FROM orders o {wsql}"
            "ORDER BY o.placed_at DESC NULLS LAST, o.id DESC "
            "LIMIT %(per)s OFFSET %(off)s",
            {**params, "per": per, "off": offset},
        ).fetchall()
        return [dict(r) for r in rows], total

    rows = conn.execute(
        "SELECT o.*, "
        "(SELECT count(*) FROM order_items oi WHERE oi.order_id = o.id) AS item_count, "
        "(SELECT max(e.occurred_at) FROM order_events e "
        " WHERE e.order_id = o.id AND e.status = 'delivered') AS delivered_at "
        f"FROM orders o {wsql}"
        "ORDER BY (o.status = ANY(%(done)s)) ASC, o.eta_date NULLS LAST, "
        "o.updated_at DESC LIMIT %(per)s",
        {**params, "per": per,
         "done": list(set(CANONICAL_STATUSES) - set(ACTIVE_STATUSES))},
    ).fetchall()
    return [dict(r) for r in rows], None


# ---------- histórico / estadísticas ----------

MADRID = ZoneInfo("Europe/Madrid")


def add_months(d: dt.date, k: int) -> dt.date:
    total = d.year * 12 + (d.month - 1) + k
    y, m = divmod(total, 12)
    return dt.date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def default_period(months: int = 12):
    """(desde, hasta) por defecto: los últimos `months` meses cerrados hoy."""
    today = dt.datetime.now(MADRID).date()
    first = today.replace(day=1)
    return add_months(first, -(months - 1)), today


def _period_filters(date_from, date_to, store):
    f = parse_date(date_from) or default_period()[0]
    t = parse_date(date_to) or default_period()[1]
    if f > t:
        f, t = t, f
    if add_months(f, 36) < t:  # tope de 37 puntos mensuales
        f = add_months(t, -36)
    where = ["((o.placed_at AT TIME ZONE %(tz)s)::date) BETWEEN %(f)s AND %(t)s",
             "o.placed_at IS NOT NULL"]
    params = {"f": f, "t": t, "tz": "Europe/Madrid"}
    if store:
        where.append("o.store = %(store)s")
        params["store"] = store.lower()
    return f, t, " AND ".join(where), params


def compute_stats(conn, date_from=None, date_to=None, store=None) -> dict:
    """Agregados en SQL para /stats y /api/stats. Nunca 500 con periodo vacío."""
    f, t, w, params = _period_filters(date_from, date_to, store)

    totals = conn.execute(
        "SELECT count(*) AS orders, "
        "COALESCE(sum(o.total) FILTER (WHERE o.status <> 'cancelled'), 0) AS spend, "
        "count(*) FILTER (WHERE o.total IS NOT NULL AND o.status <> 'cancelled') AS n_spend, "
        "count(*) FILTER (WHERE o.status = 'delivered') AS delivered, "
        "count(*) FILTER (WHERE o.status = 'cancelled') AS cancelled, "
        "count(*) FILTER (WHERE o.status = 'returned') AS returned, "
        "COALESCE(avg(EXTRACT(EPOCH FROM (e.fd - o.placed_at)) / 86400.0) "
        "  FILTER (WHERE o.status = 'delivered' AND e.fd IS NOT NULL), 0) AS avg_days "
        "FROM orders o LEFT JOIN ("
        "  SELECT order_id, min(occurred_at) AS fd FROM order_events "
        "  WHERE status = 'delivered' GROUP BY order_id) e ON e.order_id = o.id "
        f"WHERE {w}", params,
    ).fetchone()

    n = totals["orders"]
    spend = float(totals["spend"])
    n_spend = totals["n_spend"]
    by_status_rows = {r["status"]: r["count"] for r in conn.execute(
        f"SELECT status, count(*) AS count FROM orders o WHERE {w} GROUP BY status",
        params)}

    by_month = [
        {"month": r["month"], "orders": r["orders"], "spend": float(r["spend"])}
        for r in conn.execute(
            "WITH agg AS ("
            "  SELECT date_trunc('month', (o.placed_at AT TIME ZONE %(tz)s))::date AS mo, "
            "         count(*) AS orders, "
            "         COALESCE(sum(o.total) FILTER (WHERE o.status <> 'cancelled'), 0) "
            "           AS spend "
            f"  FROM orders o WHERE {w} GROUP BY 1) "
            "SELECT to_char(mm::date, 'YYYY-MM') AS month, "
            "       COALESCE(a.orders, 0) AS orders, COALESCE(a.spend, 0) AS spend "
            "FROM generate_series(date_trunc('month', %(f)s::date), "
            "                     date_trunc('month', %(t)s::date), "
            "                     interval '1 month') AS mm "
            "LEFT JOIN agg a ON a.mo = mm::date "
            "ORDER BY mm", params)
    ]

    by_store = []
    for r in conn.execute(
        "SELECT o.store, count(*) AS orders, "
        "COALESCE(sum(o.total) FILTER (WHERE o.status <> 'cancelled'), 0) AS spend, "
        "count(*) FILTER (WHERE o.total IS NOT NULL AND o.status <> 'cancelled') AS n "
        f"FROM orders o WHERE {w} GROUP BY o.store ORDER BY spend DESC, o.store",
        params):
        st_spend = float(r["spend"])
        by_store.append({"store": r["store"], "orders": r["orders"],
                         "spend": round(st_spend, 2),
                         "avg_ticket": round(st_spend / r["n"], 2) if r["n"] else 0.0})

    top_items = [
        {"name": r["name"], "units": int(r["units"]), "spend": round(float(r["spend"]), 2)}
        for r in conn.execute(
            "SELECT i.name, sum(i.quantity) AS units, "
            "COALESCE(sum(CASE WHEN o.status <> 'cancelled' AND i.unit_price IS NOT NULL "
            "                  THEN i.quantity * i.unit_price ELSE 0 END), 0) AS spend "
            "FROM order_items i JOIN orders o ON o.id = i.order_id "
            f"WHERE {w} GROUP BY i.name "
            "ORDER BY units DESC, spend DESC LIMIT 5", params)
    ]

    return {
        "period": {"from": f.isoformat(), "to": t.isoformat()},
        "totals": {
            "orders": n,
            "spend": round(spend, 2),
            "avg_ticket": round(spend / n_spend, 2) if n_spend else 0.0,
            "delivered": totals["delivered"],
            "avg_delivery_days": round(float(totals["avg_days"]), 1),
            "cancel_rate": round(totals["cancelled"] / n, 4) if n else 0.0,
            "return_rate": round(totals["returned"] / n, 4) if n else 0.0,
        },
        "by_month": by_month,
        "by_store": by_store,
        "by_status": [{"status": s, "count": by_status_rows.get(s, 0)}
                      for s in CANONICAL_STATUSES],
        "top_items": top_items,
    }


def get_order_full(conn, oid: int) -> dict | None:
    order = conn.execute("SELECT * FROM orders WHERE id = %s", (oid,)).fetchone()
    if not order:
        return None
    order = dict(order)
    order["items"] = [dict(r) for r in conn.execute(
        "SELECT * FROM order_items WHERE order_id = %s ORDER BY id", (oid,))]
    order["events"] = [dict(r) for r in conn.execute(
        "SELECT * FROM order_events WHERE order_id = %s ORDER BY occurred_at DESC, id DESC",
        (oid,))]
    order["messages"] = [dict(r) for r in conn.execute(
        "SELECT sender, subject, received_at, processed_at, message_id, store "
        "FROM processed_messages WHERE order_id = %s "
        "ORDER BY processed_at DESC, message_id", (oid,))]
    return order


def counters(conn) -> dict:
    row = conn.execute(
        "SELECT "
        "count(*) FILTER (WHERE status = ANY(%(active)s)) AS active, "
        "count(*) FILTER (WHERE status = 'delivered' AND COALESCE("
        "  (SELECT max(occurred_at) FROM order_events e "
        "   WHERE e.order_id = o.id AND e.status = 'delivered'), updated_at"
        ") >= now() - interval '7 days') AS delivered_7d, "
        "COALESCE(sum(total) FILTER (WHERE status = ANY(%(active)s)), 0) AS pending_amount "
        "FROM orders o",
        {"active": list(ACTIVE_STATUSES)},
    ).fetchone()
    return {"active": row["active"], "delivered_7d": row["delivered_7d"],
            "pending_amount": row["pending_amount"]}


def update_order(conn, oid: int, body: dict, source: str = "manual") -> dict | None:
    """PATCH manual: solo campos presentes y no nulos; evento source manual si cambia estado."""
    cur = conn.execute("SELECT * FROM orders WHERE id = %s", (oid,)).fetchone()
    if not cur:
        return None
    allowed = ("status", "eta_date", "notes", "tracking_number", "tracking_url", "carrier")
    over = first_over_limit(**{k: body.get(k) for k in (*allowed, "note")})
    if over:
        raise ValueError(f"campo demasiado largo: {over} (máx {LIMITS[over]})")
    sets, vals = [], {}
    status_changed = False
    new_status = None
    for col in allowed:
        v = body.get(col)
        if v is None:
            continue
        if col == "status":
            v = str(v).strip().lower()
            if v not in CANONICAL_STATUSES:
                raise ValueError(f"estado no válido: {v}")
            if v == cur["status"]:
                continue
            status_changed = True
            new_status = v
        elif col == "eta_date":
            v = parse_date(v)
            if v is None:
                continue
        elif col == "tracking_url":
            v = parse_url(v)  # esquemas no-http se ignoran (audit A1)
            if v is None:
                continue
        else:
            v = str(v).strip()
        sets.append(f"{col} = %(v_{col})s")
        vals[f"v_{col}"] = v
    if sets:
        conn.execute(f"UPDATE orders SET {', '.join(sets)} WHERE id = %(oid)s",
                     {**vals, "oid": oid})
    if status_changed:
        conn.execute(
            "INSERT INTO order_events (order_id, status, source, note) "
            "VALUES (%s, %s, %s, %s)",
            (oid, new_status, source,
             str(body["note"]).strip() if body.get("note") else None),
        )
    return get_order_full(conn, oid)
