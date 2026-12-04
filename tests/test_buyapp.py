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
             "order_ref": "X-REJECT-FIX", "status": "shipped",
             "received_at": "2026-12-04T12:00:00Z"}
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
    # QA 2026-12-04: ambigüos de >2 decimales con separador único se rechazan
    assert parse_money("1,234") is None, "¿1.234 o mil doscientos? no se adivina"
    assert parse_money("12,3456") is None
    assert parse_money("1.234") is None
    assert parse_money("0") == Decimal("0.00")
    assert parse_money(0) == Decimal("0.00")


def test_parse_money_entero_enorme_no_revienta():
    # N14 (Security, bajo preexistente): un int enorme (10^400) hacía que
    # math.isfinite lanzara OverflowError al convertirlo a float y el mensaje
    # reventara; ahora devuelve None. El resto de formas siguen como estaban.
    from decimal import Decimal

    from app.services import parse_money
    assert parse_money(10 ** 400) is None
    assert parse_money(float("1e400")) is None      # inf → None (ya lo era)
    assert parse_money("1" + "0" * 400) is None     # string enorme → None
    assert parse_money(59.9) == Decimal("59.90")    # lo normal intacto


def test_total_coma_en_ingest(client, auth):
    r = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("t1", "X-COMMA", status="confirmed", total="59,90")]}).json()["results"][0]
    o = client.get(f"/api/orders/{r['order_id']}").json()
    assert float(o["total"]) == 59.90


# ---- histórico y estadísticas ----

def test_api_orders_from_to_inclusivos(client, auth):
    for suf, ref, placed in (("f1", "X-FROM-A", "2026-10-01"),
                             ("f2", "X-FROM-B", "2026-11-01"),
                             ("f3", "X-FROM-C", "2026-12-01")):
        client.post("/api/ingest", headers=auth, json={"messages": [
            msg(suf, ref, status="shipped", placed_at=f"{placed}T12:00:00Z")]})
    r = client.get("/api/orders", params={"store": TEST_STORE,
                                          "from": "2026-10-01",
                                          "to": "2026-11-01"}).json()
    refs = {o["external_ref"] for o in r["orders"]}
    assert refs == {"X-FROM-A", "X-FROM-B"}, "bordes de fecha inclusivos"
    assert r["total"] == 2
    assert r["orders"][0]["external_ref"] == "X-FROM-B", "placed_at DESC"


def test_api_orders_paginacion_con_total(client, auth):
    st = TEST_STORE + "-pg"
    for suf, ref, placed in (("p1", "X-PG-1", "2026-09-01"),
                             ("p2", "X-PG-2", "2026-09-02"),
                             ("p3", "X-PG-3", "2026-09-03")):
        client.post("/api/ingest", headers=auth, json={"messages": [
            dict(msg(suf, ref, status="shipped", placed_at=f"{placed}T12:00:00Z"),
                 store=st)]})
    r1 = client.get("/api/orders", params={"store": st, "page": 1,
                                           "limit": 2}).json()
    assert [o["external_ref"] for o in r1["orders"]] == ["X-PG-3", "X-PG-2"]
    assert r1["total"] == 3 and r1["page"] == 1 and r1["pages"] == 2
    r2 = client.get("/api/orders", params={"store": st, "page": 2,
                                           "limit": 2}).json()
    assert [o["external_ref"] for o in r2["orders"]] == ["X-PG-1"]
    assert r2["total"] == 3


def test_api_stats_bd_vacia_sin_500(client, auth):
    r = client.get("/api/stats", params={"store": TEST_STORE + "-none",
                                         "from": "2000-01-01",
                                         "to": "2000-12-31"})
    assert r.status_code == 200
    j = r.json()
    assert j["totals"] == {"orders": 0, "spend": 0.0, "avg_ticket": 0.0,
                           "delivered": 0, "avg_delivery_days": 0.0,
                           "cancel_rate": 0.0, "return_rate": 0.0}
    assert j["by_store"] == [] and j["top_items"] == []
    assert all(x["orders"] == 0 for x in j["by_month"])
    assert [x["count"] for x in j["by_status"]] == [0] * 7


def test_api_stats_metricas(client, auth):
    st = TEST_STORE + "-mt"
    m = lambda suf, **kw: dict(msg(suf, kw.pop("ref"), **kw), store=st)
    client.post("/api/ingest", headers=auth, json={"messages": [
        # 1) no cancelado con total → gasta
        m("s1", ref="X-MT-1", status="confirmed", total=100,
          placed_at="2026-11-01T12:00:00Z", received_at="2026-11-01T12:00:00Z",
          items=[{"name": "Taza", "quantity": 2, "unit_price": 50}]),
        # 2) cancelado: cuenta como pedido y rate, fuera del gasto
        m("s2", ref="X-MT-2", status="cancelled", total=50,
          placed_at="2026-11-02T12:00:00Z", received_at="2026-11-02T12:00:00Z",
          items=[{"name": "Paraguas", "quantity": 1, "unit_price": 50}]),
        # 3) entregado: placed 10-nov, delivered 15-nov → 5 días
        m("s3", ref="X-MT-3", status="confirmed", total=30,
          placed_at="2026-11-10T12:00:00Z", received_at="2026-11-10T12:00:00Z"),
        m("s4", ref="X-MT-3", status="delivered", received_at="2026-11-15T12:00:00Z"),
    ]})
    j = client.get("/api/stats", params={"store": st, "from": "2026-10-01",
                                         "to": "2026-11-30"}).json()
    t = j["totals"]
    assert t["orders"] == 3
    assert t["spend"] == 130.0, "el cancelado queda fuera del gasto"
    # ticket medio coherente con el gasto: 130 entre los 2 pedidos no cancelados
    # con total (el texto literal del SPEC dividiría por los 3; documentado)
    assert t["avg_ticket"] == 65.0
    assert t["delivered"] == 1
    assert t["avg_delivery_days"] == 5.0
    assert t["cancel_rate"] == round(1 / 3, 4)
    assert t["return_rate"] == 0.0
    nov = [x for x in j["by_month"] if x["month"] == "2026-11"][0]
    assert nov["orders"] == 3 and nov["spend"] == 130.0
    assert j["by_store"] == [{"store": st, "orders": 3, "spend": 130.0,
                              "avg_ticket": 65.0}]
    tops = {x["name"]: x for x in j["top_items"]}
    assert tops["Taza"]["units"] == 2 and tops["Taza"]["spend"] == 100.0
    assert tops["Paraguas"]["units"] == 1 and tops["Paraguas"]["spend"] == 0.0, \
        "unidades cuentan, gasto del cancelado no"
    assert {x["status"]: x["count"] for x in j["by_status"]}["cancelled"] == 1


def test_paginas_html_navegacion(client):
    for path in ("/history", "/stats"):
        r = client.get(path)
        assert r.status_code == 200
        assert 'class="nav"' in r.text
        assert "Histórico" in r.text and "Estadísticas" in r.text


def test_same_origin_normalizado():
    """Bug 2026-12-04: se ignoraban esquema y puertos implícitos."""
    from app.security import _same_origin as so
    assert so("http://localhost:8510", "localhost:8510", "http")
    assert not so("http://localhost", "localhost:8510", "http")
    assert not so("https://localhost:8510", "localhost:8510", "http")
    assert not so("http://localhost:9999", "localhost:8510", "http")
    assert so("http://localhost", "localhost", "http")
    assert so("http://localhost:80", "localhost", "http")
    assert so("http://[::1]:8510", "[::1]:8510", "http")
    assert not so("http://user@localhost:8510", "localhost:8510", "http")
    assert not so("javascript:alert(1)", "localhost:8510", "http")
    assert not so("", "localhost:8510", "http")


def test_csrf_esquema_y_puerto_real(client, auth):
    oid = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("ce1", "X-CSRF2", status="confirmed")]}).json()["results"][0]["order_id"]
    host = {"Host": "localhost:8510"}

    q = client.post(f"/orders/{oid}/status", data={"status": "delivered"},
                    headers={**host, "Origin": "http://localhost"},
                    follow_redirects=False)
    assert q.status_code == 403, "http://localhost ≠ localhost:8510"
    q = client.post(f"/orders/{oid}/status", data={"status": "delivered"},
                    headers={**host, "Origin": "https://localhost:8510"},
                    follow_redirects=False)
    assert q.status_code == 403, "esquema distinto"
    q = client.post(f"/orders/{oid}/status", data={"status": "delivered"},
                    headers={**host, "Origin": "http://localhost:9999"},
                    follow_redirects=False)
    assert q.status_code == 403, "puerto distinto"
    assert client.get(f"/api/orders/{oid}").json()["status"] == "confirmed"

    q = client.post(f"/orders/{oid}/status", data={"status": "delivered"},
                    headers={**host, "Origin": "http://localhost:8510"},
                    follow_redirects=False)
    assert q.status_code == 303, "mismo origen exacto"
    # sin Origin (curl/rutina) sigue pasando
    q = client.post(f"/orders/{oid}/status", data={"status": "returned"},
                    headers=host, follow_redirects=False)
    assert q.status_code == 303


# ---- CONTRACT v1: received_at obligatorio y piso de terminales ----

def test_page_desbordante_sin_500(client, auth):
    """Security N6: OFFSET gigante desbordaba bigint → 500."""
    r = client.get("/api/orders", params={"store": TEST_STORE,
                                          "page": "99999999999999999999"})
    assert r.status_code == 200
    j = r.json()
    assert j["orders"] == [] and j["page"] == 10000 and j["total"] >= 0
    r = client.get("/api/orders", params={"store": TEST_STORE, "page": -5})
    assert r.status_code == 200 and r.json()["page"] == 1
    r = client.get("/api/orders", params={"store": TEST_STORE, "page": 0})
    j = r.json()
    assert r.status_code == 200 and j["page"] == 1 and "total" in j, \
        "page=0 no debe caer al modo histórico (QA3)"
    h = client.get("/history", params={"page": "99999999999999999999"})
    assert h.status_code == 200 and "página" in h.text
    h2 = client.get("/history", params={"page": "abc"})
    assert h2.status_code == 422  # no entero: validación de FastAPI, jamás 500
    from app.services import clamp_page
    assert clamp_page("99999999999999999999") == 10000
    assert clamp_page(None) == 1 and clamp_page(0) == 1 and clamp_page(5) == 5


def test_importes_no_finitos_no_rompen_nada(client, auth):
    """Security N7: total NaN y unit_price ±inf no deben llegar a la BD ni al JSON."""
    from decimal import Decimal as D

    from app.services import parse_money
    from conftest import MID_PREFIX
    assert parse_money(float("nan")) is None
    assert parse_money(float("inf")) is None
    assert parse_money(float("-inf")) is None
    assert parse_money(D("59.90")) == D("59.90")  # Decimal sigue igual
    assert parse_money(3) == D("3.00") and parse_money(0.5) == D("0.50")

    body = ('{"messages":[{"message_id":"%s","store":"%s","order_ref":"X-NAN",'
            '"status":"confirmed","received_at":"2026-12-04T12:00:00Z",'
            '"total": NaN,'
            '"items":[{"name":"nano","quantity":1,"unit_price": NaN},'
            '{"name":"infa","quantity":1,"unit_price": Infinity},'
            '{"name":"ok","quantity":2,"unit_price":9.99}]}]}'
            % (MID_PREFIX + "n7a", TEST_STORE))
    # content crudo: json.loads del servidor SÍ acepta los literales NaN/Infinity
    # (httpx se niega a serializarlos), igual que el curl del repro real
    r = client.post("/api/ingest",
                    headers={**auth, "Content-Type": "application/json"},
                    content=body.encode()).json()["results"][0]
    assert r["action"] == "created"  # el mensaje se procesa; los NaN se descartan
    o = client.get(f"/api/orders/{r['order_id']}").json()
    assert o["total"] is None
    prices = {it["name"]: it["unit_price"] for it in o["items"]}
    assert prices["nano"] is None and prices["infa"] is None
    assert D(str(prices["ok"])) == D("9.99")

    # un total posterior sí entra (el NaN no "reserva" el campo)
    r2 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("n7b", "X-NAN", total=19.99,
            received_at="2026-12-04T13:00:00Z")]}).json()["results"][0]
    assert r2["action"] == "updated"
    assert client.get(f"/api/orders/{r['order_id']}").json()["total"] == 19.99

    # regresión: el encoder nunca ve NaN — todas las vistas responden 200
    for path in ("/api/orders", "/api/stats", "/history", "/stats"):
        assert client.get(path).status_code == 200, path
    # y en la BD no queda ningún NUMERIC NaN
    from app import db
    with db.pool.connection() as conn:
        bad = ("(%s = 'NaN'::numeric OR %s = 'Infinity'::numeric "
               "OR %s = '-Infinity'::numeric)")
        n = conn.execute(
            f"SELECT count(*) AS c FROM orders "
            f"WHERE total IS NOT NULL AND {bad % ('total', 'total', 'total')}"
        ).fetchone()["c"]
        m = conn.execute(
            f"SELECT count(*) AS c FROM order_items "
            f"WHERE unit_price IS NOT NULL "
            f"AND {bad % ('unit_price', 'unit_price', 'unit_price')}"
        ).fetchone()["c"]
    assert n == 0 and m == 0


def test_importes_fuera_de_rango_son_ausentes(client, auth):
    """QA3: numeric(10,2) admite como máximo ±99999999.99; lo mayor, ausente."""
    from decimal import Decimal as D

    from app.services import parse_money
    assert parse_money("99999999.99") == D("99999999.99")  # máximo exacto, entra
    assert parse_money("100000000") is None
    assert parse_money(999999999.99) is None
    assert parse_money(1e308) is None and parse_money(-1e308) is None
    assert parse_money("-99999999.99") == D("-99999999.99")
    assert parse_money("-100000000.00") is None
    assert parse_money(59.9) == D("59.90")  # normales intactos

    r = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("qa3a", "final-qa3-ovf", status="confirmed", total=999999999.99,
            items=[{"name": "grande", "quantity": 1, "unit_price": 1e308},
                   {"name": "tope", "quantity": 1, "unit_price": 99999999.99}])
    ]}).json()["results"][0]
    assert r["action"] == "created"  # procesado, no rejected con "error interno"
    o = client.get(f"/api/orders/{r['order_id']}").json()
    assert o["total"] is None, "desbordante → campo ausente"
    prices = {it["name"]: it["unit_price"] for it in o["items"]}
    assert prices["grande"] is None
    assert D(str(prices["tope"])) == D("99999999.99")
    for path in ("/api/orders", "/api/stats", "/history", "/stats"):
        assert client.get(path).status_code == 200, path


def test_trazabilidad_correo_en_detalle(client, auth):
    """Correo de origen: sender guardado, escapado y en details CERRADO."""
    from conftest import MID_PREFIX
    oid = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("tr1", "X-TRACE", status="confirmed",
            subject="Tu pedido <img onerror=alert(1)> en Amazon",
            sender="Amazon <envios@amazon.es>", total=25.5,
            items=[{"name": "cable", "quantity": 1, "unit_price": 25.5}])
    ]}).json()["results"][0]["order_id"]

    # (a) persistido y visible en el JSON y en el HTML
    o = client.get(f"/api/orders/{oid}").json()
    assert len(o["messages"]) == 1
    m0 = o["messages"][0]
    assert m0["sender"] == "Amazon <envios@amazon.es>"
    assert m0["message_id"] == MID_PREFIX + "tr1" and m0["store"] == TEST_STORE
    assert m0["processed_at"], "processed_at sale para la UI"

    html = client.get(f"/orders/{oid}").text
    assert "Correo de origen (1)" in html
    assert "envios@amazon.es" in html
    # (d) cerrado por defecto
    assert '<details class="origin">' in html
    assert '<details class="origin" open' not in html and " open>" not in html

    # (b) escapado Jinja, nunca |safe
    assert "<script>alert(1)" not in html
    assert "<img onerror" not in html
    assert "&lt;envios@amazon.es&gt;" in html          # el < > del remitente
    assert "&lt;img onerror=alert(1)&gt;" in html      # el del asunto

    # sender vacío → NULL (no se pinta cadena vacía)
    oid2 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("tr2", "X-TRACE2", status="confirmed", sender="   ")
    ]}).json()["results"][0]["order_id"]
    m2 = client.get(f"/api/orders/{oid2}").json()["messages"][0]
    assert m2["sender"] is None

    # idempotencia intacta: reenviar tr1 sigue skipped
    r3 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("tr1", "X-TRACE", status="shipped")]}).json()["results"][0]
    assert r3["action"] == "skipped"

    # sender >320 → rechazado (cota)
    r4 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("tr4", "X-TRACE4", sender="x" * 321)
    ]}).json()["results"][0]
    assert r4["action"] == "rejected" and "sender" in r4["reason"]


def test_pedido_sin_mensajes_no_rompe(client, auth):
    """(c) orden sin processed_messages vinculados: detalle OK, sin details."""
    from app import db
    with db.pool.connection() as conn:
        oid = conn.execute(
            "INSERT INTO orders (store, external_ref, status) "
            "VALUES (%s, %s, 'confirmed') RETURNING id",
            (TEST_STORE, "X-NOMSG")).fetchone()["id"]
        conn.commit()
    r = client.get(f"/orders/{oid}")
    assert r.status_code == 200
    assert "Correo de origen" not in r.text
    assert client.get(f"/api/orders/{oid}").json()["messages"] == []


def test_sin_received_at_rejectado_sin_tocar_nada(client, auth):
    r = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("nr1", "X-NORECV", status="delivered",
            received_at="2020-06-01T10:00:00Z")]}).json()["results"][0]
    oid = r["order_id"]

    # con status y sin received_at → rejected
    bad = {"message_id": MID_OF("nr2"), "store": TEST_STORE,
           "order_ref": "X-NORECV", "status": "confirmed"}
    r2 = client.post("/api/ingest", headers=auth,
                     json={"messages": [bad]}).json()["results"][0]
    assert r2["action"] == "rejected" and r2["reason"] == "falta received_at"

    # sin status y sin received_at → también rejected (coherencia del contrato)
    bad2 = {"message_id": MID_OF("nr3"), "store": TEST_STORE,
            "order_ref": "X-NORECV", "tracking_number": "X"}
    r3 = client.post("/api/ingest", headers=auth,
                     json={"messages": [bad2]}).json()["results"][0]
    assert r3["action"] == "rejected" and r3["reason"] == "falta received_at"

    o = client.get(f"/api/orders/{oid}").json()
    assert o["status"] == "delivered" and o["tracking_number"] is None
    assert len(o["events"]) == 1, "los rechazados no tocan el pedido"

    # nr2 no quedó marcado como procesado: reenviarlo con fecha se procesa
    fixed = {"message_id": MID_OF("nr2"), "store": TEST_STORE,
             "order_ref": "X-NORECV", "status": "shipped",
             "received_at": "2020-06-02T10:00:00Z"}
    r4 = client.post("/api/ingest", headers=auth,
                     json={"messages": [fixed]}).json()["results"][0]
    assert r4["action"] in ("updated", "unchanged")
    assert client.get(f"/api/orders/{oid}").json()["status"] == "delivered", \
        "piso terminal: ni con fecha posterior a un evento de 2020 baja a shipped"


def test_piso_estados_terminales_aunque_la_fecha_futuro(client, auth):
    r = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("fl1", "X-FLOOR", status="delivered",
            received_at="2020-01-01T00:00:00Z", total=10)]}).json()["results"][0]
    oid = r["order_id"]

    # correo futuro que baja a shipped: ignorado, sin evento
    r2 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("fl2", "X-FLOOR", status="shipped",
            received_at="2027-01-01T00:00:00Z")]}).json()["results"][0]
    assert r2["action"] == "unchanged"
    o = client.get(f"/api/orders/{oid}").json()
    assert o["status"] == "delivered" and len(o["events"]) == 1

    # delivered → returned sí se acepta (avanzar dentro de terminales)
    r3 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("fl3", "X-FLOOR", status="returned",
            received_at="2027-06-01T00:00:00Z")]}).json()["results"][0]
    assert r3["action"] == "updated"
    o = client.get(f"/api/orders/{oid}").json()
    assert o["status"] == "returned" and len(o["events"]) == 2

    # y desde returned ya no se baja ni a delivered, aunque la fecha sea futura
    r4 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("fl4", "X-FLOOR", status="delivered",
            received_at="2027-07-01T00:00:00Z")]}).json()["results"][0]
    assert r4["action"] == "unchanged"
    assert client.get(f"/api/orders/{oid}").json()["status"] == "returned"


def test_patch_manual_si_puede_reactivar(client, auth):
    r = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("pm1", "X-REACT", status="delivered",
            received_at="2020-01-01T00:00:00Z")]}).json()["results"][0]
    p = client.patch(f"/api/orders/{r['order_id']}", headers=auth,
                     json={"status": "shipped"})
    assert p.status_code == 200 and p.json()["status"] == "shipped", \
        "el override manual sigue libre (intencional)"


# ---- N13: reprocess — reaplica un mensaje ya procesado para rellenar huecos

def test_reprocess_sin_message_id_rechaza(client, auth):
    r = client.post("/api/ingest", headers=auth, json={"messages": [
        {"store": TEST_STORE, "order_ref": "X-REPROC-NOMID",
         "received_at": "2026-12-04T12:00:00Z", "reprocess": True}]}).json()["results"][0]
    assert r["action"] == "rejected" and "message_id" in r["reason"]


def test_reprocess_message_id_inexistente_rechaza(client, auth):
    # 'reprocess' sobre un mensaje jamás procesado no tiene sentido → rejected
    r = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("rp-nuevo", "X-REPROC-NUEVO", reprocess=True,
            total=10.0)]}).json()["results"][0]
    assert r["action"] == "rejected"
    # N14b: y no se convierte en un pedido nuevo (creación arbitraria)
    found = client.get("/api/orders",
                       params={"store": TEST_STORE,
                               "q": "X-REPROC-NUEVO"}).json()["orders"]
    assert found == []


def test_reprocess_actualiza_huecos_y_sale_de_skipped(client, auth):
    # 1º ingest: pedido creado SIN artículos (el correo venía así)
    r1 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("rp1", "X-REPROC-1", status="shipped",
            total=42.0)]}).json()["results"][0]
    assert r1["action"] == "created"
    oid = r1["order_id"]

    # reenvío normal: skipped — la idempotencia por message_id sigue intacta
    r2 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("rp1", "X-REPROC-1", status="shipped",
            total=42.0)]}).json()["results"][0]
    assert r2["action"] == "skipped"

    # con reprocess:true la propuesta de la cola rellena los artículos
    r3 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("rp1", "X-REPROC-1", reprocess=True,
            items=[{"name": "Bola árbol", "quantity": 2,
                    "unit_price": 21.0}])]}).json()["results"][0]
    assert r3["action"] == "updated"
    assert r3["order_id"] == oid

    order = client.get(f"/api/orders/{oid}").json()
    assert len(order["items"]) == 1
    assert order["items"][0]["name"] == "Bola árbol"

    # el guard sigue activo: un reenvío normal después vuelve a ser skipped
    r4 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("rp1", "X-REPROC-1", status="shipped",
            total=42.0)]}).json()["results"][0]
    assert r4["action"] == "skipped"


def test_reprocess_no_retrae_el_estado(client, auth):
    r1 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("rp2", "X-REPROC-2", status="delivered",
            received_at="2026-12-01T12:00:00Z")]}).json()["results"][0]
    oid = r1["order_id"]
    # reproceso con un estado MÁS ANTIGUO y fecha más vieja: no retrocede
    r2 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("rp2", "X-REPROC-2", status="confirmed",
            received_at="2026-11-01T12:00:00Z",
            reprocess=True)]}).json()["results"][0]
    assert r2["action"] == "unchanged"
    assert client.get(f"/api/orders/{oid}").json()["status"] == "delivered"


def test_reprocess_con_nulos_no_vacia_nada(client, auth):
    r1 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("rp3", "X-REPROC-3", status="shipped", total=59.90,
            carrier="SEUR", tracking_number="SEUR123",
            items=[{"name": "Auriculares X", "quantity": 1,
                    "unit_price": 59.90}])]}).json()["results"][0]
    oid = r1["order_id"]
    r2 = client.post("/api/ingest", headers=auth, json={"messages": [
        msg("rp3", "X-REPROC-3", reprocess=True, total=None, carrier=None,
            tracking_number=None, items=None)]}).json()["results"][0]
    assert r2["action"] == "unchanged"
    order = client.get(f"/api/orders/{oid}").json()
    assert float(order["total"]) == 59.90
    assert order["carrier"] == "SEUR"
    assert order["tracking_number"] == "SEUR123"
    assert len(order["items"]) == 1


def MID_OF(suffix):
    from conftest import MID_PREFIX
    return MID_PREFIX + suffix
