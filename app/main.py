"""buyapp — API de ingest + dashboard server-rendered."""
from __future__ import annotations

import datetime as dt
import hmac
import logging
import os
from contextlib import asynccontextmanager
from decimal import Decimal
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import db, services as svc
from .security import BodyLimit, OriginGuard

MADRID = ZoneInfo("Europe/Madrid")
MAX_BATCH = 500
MAX_BODY = 1_048_576  # 1 MB (audit M2)
log = logging.getLogger("buyapp")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.open_pool()
    db.apply_schema()
    yield
    db.close_pool()


app = FastAPI(title="buyapp", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)  # audit L1
app.add_middleware(BodyLimit, max_body=MAX_BODY)
app.add_middleware(OriginGuard)
BASE = os.path.dirname(os.path.abspath(__file__))
app.mount("/static", StaticFiles(directory=os.path.join(BASE, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE, "templates"))


# ---------- helpers Jinja ----------
def _madrid_dt(value) -> str:
    if not value:
        return "—"
    if isinstance(value, dt.datetime):
        return value.astimezone(MADRID).strftime("%d/%m/%Y %H:%M")
    return str(value)


def _es_date(value) -> str:
    if not value:
        return "—"
    if isinstance(value, (dt.date, dt.datetime)):
        return value.strftime("%d/%m/%Y")
    return str(value)


def _money(value, currency="EUR") -> str:
    if value is None:
        return "—"
    txt = f"{Decimal(value):,.2f}".replace(",", "·").replace(".", ",")
    sym = "€" if currency == "EUR" else f" {currency}"
    return f"{txt} {sym}".replace("  ", " ")


def _is_late(order) -> bool:
    eta = order.get("eta_date")
    return (order.get("status") in svc.ACTIVE_STATUSES and isinstance(eta, dt.date)
            and eta < dt.datetime.now(MADRID).date())


templates.env.filters["madrid_dt"] = _madrid_dt
templates.env.filters["es_date"] = _es_date
templates.env.filters["money"] = _money
templates.env.globals["STATUS_LABELS"] = svc.STATUS_LABELS
templates.env.globals["CANONICAL"] = svc.CANONICAL_STATUSES
templates.env.globals["is_late"] = _is_late


# ---------- auth ----------
def require_token(request: Request) -> None:
    expected = os.environ.get("INGEST_TOKEN", "")
    header = request.headers.get("Authorization", "")
    if not expected or not hmac.compare_digest(  # audit M3: tiempo constante
            header.encode("utf-8"), f"Bearer {expected}".encode("utf-8")):
        raise HTTPException(status_code=401, detail="token de ingest no válido")


# ---------- API ----------
@app.get("/health")
def health():
    try:
        with db.pool.connection() as conn:
            conn.execute("SELECT 1")
    except Exception:
        return JSONResponse({"status": "error"}, status_code=503)
    return {"status": "ok"}


@app.post("/api/ingest")
def ingest(request: Request, payload: dict):
    require_token(request)
    messages = payload.get("messages")
    if not isinstance(messages, list):
        raise HTTPException(status_code=400, detail="se esperaba 'messages' como lista")
    if len(messages) > MAX_BATCH:
        raise HTTPException(status_code=400,
                            detail=f"lote máximo {MAX_BATCH} mensajes")
    results = []
    for msg in messages:
        mid = str(msg.get("message_id")) if isinstance(msg, dict) and msg.get("message_id") else None
        try:
            with db.pool.connection() as conn:
                r = svc.process_message(conn, msg)
                conn.commit()
        except Exception:  # error por mensaje no rompe el lote
            log.exception("ingest: fallo procesando mensaje %s", mid)
            r = svc._result(mid, None, "rejected", "error interno")  # audit L2
        results.append(r)
    return {"results": results}


@app.get("/api/orders")
def api_orders(status: str | None = None, store: str | None = None,
               q: str | None = None, limit: int = 300):
    limit = max(1, min(limit, 500))
    with db.pool.connection() as conn:
        rows = svc.query_orders(conn, status=status, store=store, q=q, limit=limit)
    return {"orders": [dict(r) for r in rows]}


@app.get("/api/orders/{oid}")
def api_order(oid: int):
    with db.pool.connection() as conn:
        order = svc.get_order_full(conn, oid)
    if not order:
        raise HTTPException(status_code=404, detail="pedido no encontrado")
    return order


@app.patch("/api/orders/{oid}")
def api_patch_order(oid: int, request: Request, body: dict):
    require_token(request)
    with db.pool.connection() as conn:
        try:
            order = svc.update_order(conn, oid, body, source="manual")
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(status_code=400, detail=str(exc))
        if not order:
            conn.rollback()
            raise HTTPException(status_code=404, detail="pedido no encontrado")
        conn.commit()
    return order


# ---------- Dashboard ----------
@app.get("/", response_class=HTMLResponse)
def index(request: Request, status: str | None = None, store: str | None = None,
          q: str | None = None):
    if status and status not in svc.CANONICAL_STATUSES:
        status = None
    with db.pool.connection() as conn:
        orders = svc.query_orders(conn, status=status, store=store, q=q)
        stats = svc.counters(conn)
        stores = [r["store"] for r in conn.execute(
            "SELECT DISTINCT store FROM orders ORDER BY store")]
    return templates.TemplateResponse(request, "index.html", {
        "orders": orders, "stats": stats, "stores": stores,
        "status": status or "", "store": store or "", "q": q or "",
    })


@app.get("/orders/{oid}", response_class=HTMLResponse)
def order_page(request: Request, oid: int):
    with db.pool.connection() as conn:
        order = svc.get_order_full(conn, oid)
    if not order:
        raise HTTPException(status_code=404, detail="pedido no encontrado")
    return templates.TemplateResponse(request, "order.html", {"o": order})


@app.post("/orders/{oid}/status")
def order_status_form(oid: int, status: str = Form(...), note: str = Form("")):
    """Formulario del detalle. No expone el token: usa la misma lógica interna que
    PATCH /api/orders/{id} con source='manual' (GET/POST de UI en red local, según SPEC)."""
    if status not in svc.CANONICAL_STATUSES:
        raise HTTPException(status_code=400, detail="estado no válido")
    with db.pool.connection() as conn:
        try:
            order = svc.update_order(conn, oid, {"status": status, "note": note or None},
                                     source="manual")
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(status_code=400, detail=str(exc))
        if not order:
            conn.rollback()
            raise HTTPException(status_code=404, detail="pedido no encontrado")
        conn.commit()
    return RedirectResponse(url=f"/orders/{oid}", status_code=303)
