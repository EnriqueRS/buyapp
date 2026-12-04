#!/usr/bin/env python3
"""Seed de pedidos de ejemplo para probar la UI de buyapp.

Todos los pedidos demo llevan external_ref con prefijo 'DEMO-', así se pueden
borrar sin tocar datos reales:

    docker compose exec buyapp python scripts/seed_demo.py           # insertar
    docker compose exec -T buyapp python scripts/seed_demo.py --reset  # borrar

Idempotente: repite UPSERT por (store, external_ref), no duplica.
"""
from __future__ import annotations

import datetime as dt
import os
import sys
from decimal import Decimal
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.db import conninfo_from_env, SCHEMA_PATH  # noqa: E402

DEMO_PREFIX = "DEMO-"


def conn_ctx():
    return psycopg.connect(conninfo_from_env(), row_factory=dict_row)


def reset(conn) -> int:
    cur = conn.execute("DELETE FROM orders WHERE external_ref LIKE %s", (DEMO_PREFIX + "%",))
    conn.execute("DELETE FROM processed_messages WHERE store = 'demo'")
    conn.commit()
    return cur.rowcount


def seed(conn) -> int:
    conn.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
    today = dt.date.today()
    orders = [
        dict(store="amazon", ref="DEMO-112-3344556-7788990", status="out_for_delivery",
             total=Decimal("24.99"), currency="EUR", eta=today, carrier="Amazon Logistics",
             tn="TBA31415926535", tu="https://www.amazon.es/gp/track?id=TBA31415926535",
             title="Cargador USB-C 100W + cable 3m",
             placed=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2),
             items=[("Cargador USB-C 100W", 1, "21.99"), ("Cable USB-C 3m", 1, "3.00")]),
        dict(store="aliexpress", ref="DEMO-810293847566", status="shipped",
             total=Decimal("13.50"), currency="EUR", eta=today - dt.timedelta(days=50),
             carrier="Cainiao", tn="LP9988776655CN",
             tu="https://global.cainiao.com/detail.htm?mailNoList=LP9988776655CN",
             title="Lote de 10 ganchos adhesivos",
             placed=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=65),
             items=[("Ganchos adhesivos 10 uds", 1, "6.75"), ("Soporte mural baño", 1, "6.75")]),
        dict(store="shein", ref="DEMO-GL2024X889900", status="preparing",
             total=Decimal("31.20"), currency="EUR", eta=today + dt.timedelta(days=6),
             carrier=None, tn=None, tu=None, title="2 artículos (ropa)",
             placed=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1),
             items=[("Camiseta técnica running", 2, "11.10"), ("Calcetiles compresión", 1, "9.00")]),
        dict(store="miravia", ref="DEMO-MRV-66778899", status="confirmed",
             total=Decimal("189.00"), currency="EUR", eta=today + dt.timedelta(days=2),
             carrier=None, tn=None, tu=None, title="Xiaomi Redmi Pad SE 8+256",
             placed=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=6),
             items=[("Xiaomi Redmi Pad SE 8/256", 1, "189.00")]),
        dict(store="pccomponentes", ref="DEMO-PCC-2024-554433", status="delivered",
             total=Decimal("74.85"), currency="EUR", eta=today - dt.timedelta(days=35),
             carrier="GLS", tn="GLS5544332211", tu="https://gls-group.com/ES/es/home/",
             title="SSD NVMe 1TB + pasta térmica",
             placed=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=40),
             items=[("SSD NVMe 1TB Kingston NV3", 1, "69.90"), ("Pasta térmica MX-4", 1, "4.95")]),
    ]
    for o in orders:
        cur = conn.execute(
            "SELECT id, status FROM orders WHERE store=%s AND external_ref=%s",
            (o["store"], o["ref"])).fetchone()
        if cur:
            oid, prev = cur["id"], cur["status"]
            conn.execute(
                "UPDATE orders SET status=%s, total=%s, eta_date=%s, carrier=%s, "
                "tracking_number=%s, tracking_url=%s, title=%s, placed_at=%s, notes=%s "
                "WHERE id=%s",
                (o["status"], o["total"], o["eta"], o["carrier"], o["tn"], o["tu"],
                 o["title"], o["placed"], "pedido de ejemplo (seed_demo)", oid))
            if prev != o["status"]:
                conn.execute("INSERT INTO order_events (order_id, status, source, note) "
                             "VALUES (%s,%s,'manual','re-seed demo')", (oid, o["status"]))
        else:
            oid = conn.execute(
                "INSERT INTO orders (store, external_ref, status, total, currency, placed_at, "
                "eta_date, carrier, tracking_number, tracking_url, title, notes) "
                "VALUES (%s,%s,%s,%s,'EUR',%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (o["store"], o["ref"], o["status"], o["total"], o["placed"], o["eta"],
                 o["carrier"], o["tn"], o["tu"], o["title"],
                 "pedido de ejemplo (seed_demo)")).fetchone()["id"]
            conn.execute("INSERT INTO order_events (order_id, status, occurred_at, source) "
                         "VALUES (%s,'confirmed',%s,'email')",
                         (oid, o["placed"]))
            if o["status"] != "confirmed":
                conn.execute("INSERT INTO order_events "
                             "(order_id, status, occurred_at, source, note) "
                             "VALUES (%s,%s,%s,'email','seguimiento demo')",
                             (oid, o["status"], o["placed"] + dt.timedelta(days=5)))
        conn.execute("DELETE FROM order_items WHERE order_id=%s", (oid,))
        for name, qty, price in o["items"]:
            conn.execute("INSERT INTO order_items (order_id, name, quantity, unit_price) "
                         "VALUES (%s,%s,%s,%s)", (oid, name, qty, Decimal(price)))
    conn.commit()
    return len(orders)


def main() -> None:
    with conn_ctx() as c:
        if "--reset" in sys.argv:
            n = reset(c)
            print(f"reset: {n} pedidos demo borrados")
        else:
            n = seed(c)
            print(f"seed: {n} pedidos demo listos (borrar con --reset)")


if __name__ == "__main__":
    main()
