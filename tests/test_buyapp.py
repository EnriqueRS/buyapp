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
