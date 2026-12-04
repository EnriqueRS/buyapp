"""Tests de los 5 casos del SPEC (necesitan BD real; ver README).

Ejecución: docker compose --profile test run --rm tests
Cada ejecución usa una tienda 'pytest-<run>' única y la borra al terminar.
"""
import datetime as dt

from conftest import MID_FIX, TEST_STORE, msg


def actions(results):
    return [r["action"] for r in results]


def test_ingest_sin_token_devuelve_401(client):
    assert client.post("/api/ingest", json={"messages": []}).status_code == 401


def test_idempotencia_mismo_message_id(client, auth):
    m = msg("i1", "X-IDEMP", status="confirmed", total=10.0,
            items=[{"name": "Cable", "quantity": 1}])
    r1 = client.post("/api/ingest", json={"messages": [m]}, headers=auth)
    assert r1.status_code == 200
    first = r1.json()["results"][0]
    assert first["action"] == "created"
    oid = first["order_id"]

    r2 = client.post("/api/ingest", json={"messages": [m]}, headers=auth)
    second = r2.json()["results"][0]
    assert second["action"] == "skipped"
    assert second["order_id"] == oid

    orders = client.get("/api/orders", params={"store": TEST_STORE}).json()["orders"]
    dupes = [o for o in orders if o["external_ref"] == "X-IDEMP"]
    assert len(dupes) == 1, "el mismo message_id no debe duplicar el pedido"


def test_evento_solo_al_cambiar_estado(client, auth):
    ref = "X-EVENTS"
    r = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("e1", ref, status="confirmed"),
        msg("e2", ref, status="confirmed"),                 # mismo estado: sin evento
        msg("e3", ref, status="shipped"),                   # cambia: evento nuevo
        msg("e4", ref, title="reenvío"),                    # solo título: sin evento
    ]}).json()["results"]
    assert actions(r) == ["created", "unchanged", "updated", "updated"]
    oid = r[0]["order_id"]

    order = client.get(f"/api/orders/{oid}").json()
    assert order["status"] == "shipped"
    assert order["title"] == "reenvío"
    assert {e["status"] for e in order["events"]} == {"confirmed", "shipped"}
    assert len(order["events"]) == 2


def test_campos_nulos_no_sobrescriben(client, auth):
    ref = "X-NULLS"
    r = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("n1", ref, status="shipped", total=59.90, currency="EUR",
            carrier="SEUR", tracking_number="SEUR123", eta_date="2026-12-08",
            items=[{"name": "Auriculares X", "quantity": 1, "unit_price": 59.90}]),
    ]}).json()["results"][0]
    oid = r["order_id"]
    assert r["action"] == "created"

    r2 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("n2", ref, total=None, carrier=None, tracking_number=None,
            eta_date=None, title=None, items=None)]}).json()["results"][0]
    assert r2["action"] == "unchanged"

    order = client.get(f"/api/orders/{oid}").json()
    assert float(order["total"]) == 59.90
    assert order["carrier"] == "SEUR"
    assert order["tracking_number"] == "SEUR123"
    assert order["eta_date"] == "2026-12-08"
    assert len(order["items"]) == 1


def test_rechazo_sin_order_ref_sin_romper_lote(client, auth):
    bad = {"message_id": MID_FIX, "store": TEST_STORE, "order_ref": ""}
    good = msg("g1", "X-REJECT-OK", status="confirmed")
    r = client.post("/api/ingest", headers=auth,
                    json={"messages": [bad, good]}).json()["results"]
    assert len(r) == 2, "un mensaje malo no debe abortar el lote"
    assert r[0]["action"] == "rejected" and "order_ref" in r[0]["reason"]
    assert r[0]["order_id"] is None
    assert r[1]["action"] == "created"
    # el rechazado no queda en processed_messages: reenviarlo corregido se crea
    fixed = {"message_id": MID_FIX, "store": TEST_STORE,
             "order_ref": "X-REJECT-FIX", "status": "shipped"}
    r2 = client.post("/api/ingest", headers=auth,
                     json={"messages": [fixed]}).json()["results"][0]
    assert r2["action"] == "created"


def test_orden_de_listado(client, auth):
    today = dt.date.today()
    d = lambda n: (today + dt.timedelta(days=n)).isoformat()
    client.post("/api/ingest", headers=auth, json={"messages": [
        msg("o1", "X-SIN-ETA", status="shipped"),                     # activo sin fecha
        msg("o2", "X-ETA-HOY", status="confirmed", eta_date=d(0)),    # activo, hoy
        msg("o3", "X-ETA-LUEGO", status="shipped", eta_date=d(4)),    # activo, +4d
        msg("o4", "X-ENTREGADO", status="delivered", eta_date=d(-2)), # terminado
    ]})

    orders = client.get("/api/orders", params={"store": TEST_STORE}).json()["orders"]
    refs = [o["external_ref"] for o in orders]
    pos = {r: refs.index(r) for r in
           ("X-ETA-HOY", "X-ETA-LUEGO", "X-SIN-ETA", "X-ENTREGADO")}
    assert pos["X-ETA-HOY"] < pos["X-ETA-LUEGO"] < pos["X-SIN-ETA"] < pos["X-ENTREGADO"], (
        "activos por eta asc (sin eta al final) y terminados detrás")


# ---- endurecimiento (auditoría 2026-12-04) ----

def test_xss_tracking_url_e_image_url_esquema(client, auth):
    r = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("x1", "X-XSS", status="shipped", tracking_url="javascript:alert(1)",
            items=[{"name": "Goma", "quantity": 1, "image_url": "javascript:x"}]),
    ]}).json()["results"][0]
    assert r["action"] == "created"
    oid = r["order_id"]
    o = client.get(f"/api/orders/{oid}").json()
    assert o["tracking_url"] is None, "esquema javascript no debe guardarse"
    assert o["items"][0]["image_url"] is None
    html = client.get(f"/orders/{oid}").text
    assert "javascript:" not in html, "el HTML de la página no debe contener el payload"

    # https válido (incluso en mayúsculas) sí se guarda
    client.post("/api/ingest", headers=auth, json={"messages": [
        msg("x2", "X-XSS", tracking_url="HTTPS://track.example/t/1")]})
    o = client.get(f"/api/orders/{oid}").json()
    assert o["tracking_url"] == "HTTPS://track.example/t/1"
    # PATCH con esquema inválido: se ignora, conserva el valor previo
    p = client.patch(f"/api/orders/{oid}", headers=auth,
                     json={"tracking_url": "javascript:alert(2)"})
    assert p.status_code == 200
    assert p.json()["tracking_url"] == "HTTPS://track.example/t/1"


def test_csrf_origin_cross_site(client, auth):
    oid = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("c1", "X-CSRF", status="confirmed")]}).json()["results"][0]["order_id"]

    q = client.post(f"/orders/{oid}/status",
                    data={"status": "delivered", "note": "x"},
                    headers={"Origin": "https://evil.example"})
    assert q.status_code == 403
    assert client.get(f"/api/orders/{oid}").json()["status"] == "confirmed", \
        "un Origin cross-site no debe mutar el pedido"

    q2 = client.post(f"/orders/{oid}/status", data={"status": "delivered"},
                     headers={"Sec-Fetch-Site": "cross-site"})
    assert q2.status_code == 403

    q3 = client.post(f"/orders/{oid}/status", data={"status": "delivered"},
                     headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert q3.status_code == 303  # mismo origen permitido
    assert client.get(f"/api/orders/{oid}").json()["status"] == "delivered"


def test_body_limit_content_length(client, auth):
    big = {"messages": [msg("bl", "X-BIG", title="a" * 2_000_000)]}
    assert client.post("/api/ingest", json=big, headers=auth).status_code == 413


def test_body_limit_middleware_sin_content_length():
    """Corte del stream (chunked sin Content-Length): 413 sin leer el cuerpo entero."""
    import asyncio

    from app.security import BodyLimit

    async def sink(scope, receive, send):
        while True:
            m = await receive()
            if m["type"] != "http.request" or not m.get("more_body"):
                break

    mw = BodyLimit(sink, max_body=16)
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"x" * 32, "more_body": False}

    async def send(msg):
        sent.append(msg)

    scope = {"type": "http", "method": "POST", "headers": [], "path": "/x",
             "query_string": b"", "root_path": ""}
    asyncio.run(mw(scope, receive, send))
    assert any(m.get("status") == 413 for m in sent if m["type"] == "http.response.start")


def test_campos_largos(client, auth):
    r = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("L1", "X-LONG", title="a" * 201)]}).json()["results"][0]
    assert r["action"] == "rejected" and "title" in r["reason"]

    oid = r2 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("L2", "X-LONG2", status="confirmed")]}).json()["results"][0]["order_id"]
    p = client.patch(f"/api/orders/{oid}", headers=auth, json={"notes": "b" * 2001})
    assert p.status_code == 400


def test_openapi_oculto(client):
    assert client.get("/openapi.json").status_code == 404


# ---- correcciones QA 2026-12-04 ----

def test_guard_monotonia_correo_anticuado(client, auth):
    r = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("gm1", "X-STALE", status="shipped", received_at="2026-12-01T10:00:00Z",
            tracking_url="https://track.example/x")]}).json()["results"][0]
    assert r["action"] == "created"
    oid = r["order_id"]

    # correo de 2020 que "retrocede" a confirmed: ignora el estado, solo rellena huecos
    r2 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("gm2", "X-STALE", status="confirmed", received_at="2020-01-01T00:00:00Z",
            tracking_number="OLDTN", carrier="CORREOS")]}).json()["results"][0]
    assert r2["action"] == "updated"  # rellena tracking_number/carrier
    o = client.get(f"/api/orders/{oid}").json()
    assert o["status"] == "shipped", "un correo antiguo no debe retroceder el estado"
    assert o["tracking_number"] == "OLDTN"
    assert len(o["events"]) == 1, "sin evento nuevo por correo anticuado"

    # correo posterior al último evento sí puede cambiar el estado (aunque retroceda)
    r3 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("gm3", "X-STALE", status="cancelled", received_at="2027-01-01T00:00:00Z",
            tracking_number="NOPE")]})  .json()["results"][0]
    assert r3["action"] == "updated"
    o = client.get(f"/api/orders/{oid}").json()
    assert o["status"] == "cancelled"
    assert o["tracking_number"] == "NOPE", "correo posterior: rige la regla normal " \
        "(no nulo sobrescribe)"
    assert len(o["events"]) == 2


def test_parse_money_formatos():
    from decimal import Decimal

    from app.services import parse_money
    assert parse_money("59,90") == Decimal("59.90")
    assert parse_money("1.234,56") == Decimal("1234.56")
    assert parse_money("1,234.56") == Decimal("1234.56")
    assert parse_money("abc") is None
    assert parse_money("12,345.678") is None
    assert parse_money("1,23.456") is None
    assert parse_money(59.9) == Decimal("59.90")
    assert parse_money("59.90") == Decimal("59.90")
    assert parse_money("") is None and parse_money(None) is None


def test_total_coma_en_ingest(client, auth):
    r = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("t1", "X-COMMA", status="confirmed", total="59,90")]}).json()["results"][0]
    o = client.get(f"/api/orders/{r['order_id']}").json()
    assert float(o["total"]) == 59.90
