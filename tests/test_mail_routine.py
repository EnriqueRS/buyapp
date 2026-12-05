"""Tests del parser de la rutina de correo (scripts/mail_routine.py).
Solo capa pura + dry-run con monkeypatch: nunca red, nunca himalaya real,
nunca la BD."""
import json
import os
import stat
import time
from datetime import datetime, timedelta, timezone

import pytest

from scripts import mail_routine as mr


@pytest.fixture(autouse=True)
def _sin_red_completitud(monkeypatch):
    """N18c: la consulta de completitud nunca toca red en los tests; por
    defecto responde 'incompleto' (False) para no cambiar el encolado previo.
    Un test puede sobrescribir mr._fetch_order_complete con su monkeypatch."""
    monkeypatch.setattr(mr, "_fetch_order_complete", lambda *a, **k: False)


def mail(subject, frm, mid, date, body=None, html=None,
         auth="spf=pass dkim=pass"):
    hdrs = [f"Message-ID: {mid}", f"From: {frm}", "To: Destinatario <user@example.org>",
            f"Subject: {subject}", f"Date: {date}", "MIME-Version: 1.0"]
    if auth:
        hdrs.append(f"Authentication-Results: mx.example.org; {auth}")
    if html is not None:
        hdrs.append('Content-Type: text/html; charset="utf-8"')
        raw = "\r\n".join(hdrs) + "\r\n\r\n" + html
    else:
        hdrs.append('Content-Type: text/plain; charset="utf-8"')
        raw = "\r\n".join(hdrs) + "\r\n\r\n" + (body or "")
    return raw.encode()


AMZ_OK = mail(
    "Tu pedido 402-1234567-1234567 ha sido enviado",
    "Amazon <envios@amazon.es>", "<abc-123@email.amazon.com>",
    "Thu, 03 Dec 2026 10:15:00 +0100",
    body="Hola,\nTu pedido 402-1234567-1234567 ha sido enviado.\n"
         "1 x Auriculares Bluetooth SoundCore\n"
         "Total: 59,90 €\nTransportista: Amazon Logistics\n"
         "Número de seguimiento: TBA123456789123\n"
         "https://www.amazon.es/gp/track?orderID=402-1234567-1234567")


def test_amazon_basico():
    msgs, drop = mr.build_messages(AMZ_OK)
    assert drop is None and len(msgs) == 1
    m = msgs[0]
    assert m["store"] == "amazon"
    assert m["order_ref"] == "402-1234567-1234567"
    assert m["status"] == "shipped"
    assert m["message_id"] == "<abc-123@email.amazon.com>"   # tal cual
    assert m["sender"] == "Amazon <envios@amazon.es>"
    assert m["total"] == 59.9
    assert m["received_at"].startswith("2026-12-03")
    assert m["tracking_number"] == "TBA123456789123"
    assert m["carrier"] == "Amazon Logistics"
    assert any(i["name"] == "Auriculares Bluetooth SoundCore" for i in m["items"])
    assert "example.org" not in m["message_id"]              # sin correo del usuario


def test_amazon_css_no_genera_refs_basura():
    # el bug del prototipo: prefers-color-scheme y "notificaremos" como refs
    html = ("<html><head><style>@media (prefers-color-scheme: dark)"
            "{body{color:#fff}}</style></head><body>"
            "<p>No te notificaremos cuando llegue.</p>"
            "<p>Tu pedido 402-9876543-2109876 ha sido enviado</p>"
            "<p>Pedido 402-9876543-2109876: 1 x Cable HDMI 2 m</p>"
            "</body></html>")
    raw = mail("Tu pedido ha sido enviado", "Amazon <shipment@amazon.es>",
               "<css-1@amazon.es>", "Fri, 04 Dec 2026 09:00:00 +0100", html=html)
    msgs, drop = mr.build_messages(raw)
    assert drop is None
    assert [m["order_ref"] for m in msgs] == ["402-9876543-2109876"]
    assert "ers-color-scheme" not in str(msgs)
    assert "tificaremos" not in str(msgs)


def test_dos_pedidos_sufijo_determinista():
    body = ("Confirmación de tus 2 pedidos:\n"
            "Pedido 402-1111111-1111111 enviado\n"
            "Pedido 402-2222222-2222222 confirmado\n")
    raw = mail("Tus pedidos", "Amazon <cs-reply@amazon.co.uk>",
               "<two-1@amazon.co.uk>", "Fri, 04 Dec 2026 08:00:00 +0100", body=body)
    msgs, drop = mr.build_messages(raw)
    assert drop is None and len(msgs) == 2
    ids = [m["message_id"] for m in msgs]
    assert ids == ["<two-1@amazon.co.uk>#1", "<two-1@amazon.co.uk>#2"]
    assert {m["order_ref"] for m in msgs} == {"402-1111111-1111111",
                                              "402-2222222-2222222"}
    # determinista: mismo input → mismo output
    msgs2, _ = mr.build_messages(raw)
    assert msgs2 == msgs


def test_digest_multipedido_se_descarta():
    body = "\n".join(f"Pedido 402-{i:07d}-{i:07d} entregado" for i in range(1, 5))
    raw = mail("Resumen de tus pedidos", "Amazon <auto-confirm@amazon.es>",
               "<dig-1@amazon.es>", "Fri, 04 Dec 2026 08:00:00 +0100", body=body)
    msgs, drop = mr.build_messages(raw)
    assert msgs == [] and drop == "digest"


def test_shein_corroboracion_y_envio():
    body = ("¡Tu pedido va en camino!\nReferencia de pedido SHEIN2026120400789\n"
            "SHEIN2026120400789: 3 artículos\nEntrega estimada: 8-12")
    raw = mail("Tu pedido va en camino", "SHEIN <order@mail.shein.com>",
               "<sh-1@shein.com>", "Thu, 03 Dec 2026 18:00:00 +0100", body=body)
    msgs, drop = mr.build_messages(raw)
    assert drop is None
    assert msgs[0]["store"] == "shein"
    assert msgs[0]["order_ref"] == "SHEIN2026120400789"
    assert msgs[0]["status"] == "shipped"
    assert msgs[0]["eta_date"] == "2026-12-08"


def test_aliexpress_ref_digital_y_fecha_texto():
    body = ("Hemos recibido tu pedido\nNº de pedido: 810293847566\n"
            "Entrega estimada: 12 de diciembre\nTotal: 1.234,56 €")
    raw = mail("Pedido confirmado", "AliExpress <transaction@notice.aliexpress.com>",
               "<ali-1@aliexpress.com>", "Mon, 30 Nov 2026 09:00:00 +0100", body=body)
    msgs, drop = mr.build_messages(raw)
    assert drop is None
    m = msgs[0]
    assert m["order_ref"] == "810293847566" and m["status"] == "confirmed"
    assert m["total"] == 1234.56
    assert m["eta_date"] == "2026-12-12"


def test_tienda_nueva_usa_dominio_raiz():
    body = ("Gracias por tu pedido. Pedido GC99887766 en preparación.\n"
            "GC99887766 - total 45,00 €\n1 x Lámpara de escritorio LED")
    raw = mail("Confirmación de pedido GC99887766",
               "GrandCity <pedidos@grandcity.es>", "<gc-1@grandcity.es>",
               "Wed, 02 Dec 2026 12:00:00 +0100", body=body)
    msgs, drop = mr.build_messages(raw)
    assert drop is None
    assert msgs[0]["store"] == "grandcity"
    assert msgs[0]["order_ref"] == "GC99887766"
    assert msgs[0]["status"] == "preparing"


def test_descartes_obligatorios():
    cases = {
        "marketing": mail("¡Rebajas 70% solo hoy en SHEIN!", "SHEIN <deals@shein.com>",
                          "<mk-1@shein.com>", "Fri, 04 Dec 2026 08:00:00 +0100",
                          body="Ofertas para ti, basado en tus compras"),
        "review": mail("Valora tu compra 402-1234567-1234567",
                       "Amazon <reviews@amazon.es>", "<rv-1@amazon.es>",
                       "Fri, 04 Dec 2026 08:00:00 +0100",
                       body="¿Qué te ha parecido tu pedido 402-1234567-1234567?"),
        "account_notice": mail("Confirma tu nueva contraseña", "Amazon <no-reply@amazon.es>",
                               "<ac-1@amazon.es>", "Fri, 04 Dec 2026 08:00:00 +0100",
                               body="Inicia sesión para verificar tu identidad"),
        "carrier_notice": mail("Tu paquete GLS en reparto hoy",
                               "GLS <tracking@gls-spain.es>", "<gls-1@gls.es>",
                               "Fri, 04 Dec 2026 08:00:00 +0100",
                               body="Envío 2026120412345 en reparto hoy"),
        "spf_dkim_fail": mail("Tu pedido 402-1234567-1234567 enviado",
                              "Amazon <phish@amazon.es>", "<spf-1@amazon.es>",
                              "Fri, 04 Dec 2026 08:00:00 +0100",
                              body="Pedido 402-1234567-1234567", auth="spf=fail"),
        "not_a_store": mail("Reenvío de tu pedido", "Ana <ana@gmail.com>",
                            "<u-1@example.org>", "Fri, 04 Dec 2026 08:00:00 +0100",
                            body="tu pedido 402-1234567-1234567"),
        "no_order_ref": mail("Tu pedido va en camino", "SHEIN <order@mail.shein.com>",
                             "<nr-1@shein.com>", "Fri, 04 Dec 2026 08:00:00 +0100",
                             body="Consulta el estado desde tu cuenta"),
    }
    for want, raw in cases.items():
        msgs, drop = mr.build_messages(raw)
        assert msgs == [] and drop == want, f"{want}: got {drop}"


def test_temu_entregado():
    body = ("Pedido TM20261201987654 entregado\n"
            "2 x Calcetines deportivos\nTotal: 15,98 €\n"
            "https://www.temu.com/order-tracking?id=TM20261201987654")
    raw = mail("Tu pedido ha sido entregado",
               "Temu <order-noreply@temu.com>", "<tm-1@temu.com>",
               "Sat, 05 Dec 2026 20:00:00 +0100", body=body)
    msgs, drop = mr.build_messages(raw)
    assert drop is None
    m = msgs[0]
    assert m["store"] == "temu" and m["status"] == "delivered"
    assert m["order_ref"] == "TM20261201987654"
    assert m["tracking_url"].startswith("https://")
    assert m["total"] == 15.98


def test_message_id_largo_sha256():
    long_mid = "<" + "x" * 150 + "@amazon.es>"
    raw = mail("Tu pedido 402-1234567-1234567", "Amazon <cs@amazon.es>",
               long_mid, "Fri, 04 Dec 2026 08:00:00 +0100",
               body="Pedido 402-1234567-1234567 confirmado")
    msgs, drop = mr.build_messages(raw)
    assert drop is None
    import hashlib
    assert msgs[0]["message_id"] == hashlib.sha256(long_mid.encode()).hexdigest()
    assert len(msgs[0]["message_id"]) == 64


def test_clean_ref_rechaza_basura():
    for bad in ["ers-color-scheme", "tificaremos", "Consulta", "2026-12-04",
                "http:", "a", "12-3", "prefers", "dark", "ab1"]:
        assert mr.clean_ref(bad) == "", bad
    for good in ["810293847566", "SHEIN2026120400789", "GC99887766",
                 "402-1234567-1234567", "LP9988776655CN"]:
        assert mr.clean_ref(good) == good, good


def test_ref_con_barra_no_se_trunca():
    # N16 (Security, medio): una referencia con barra ('ABC123/456') se truncaba
    # en la '/' y creaba un pedido fantasma con la ref parcial. El patrón de ref
    # y el limpiador ahora admiten '/'; las refs de otras tiendas (numéricas,
    # alfanuméricas, con guiones) no cambian.
    assert mr.clean_ref("ABC123/456") == "ABC123/456"
    assert mr.clean_ref("ABC/123/456") == "ABC/123/456"
    # no-regresión: refs sin barra siguen intactas
    assert mr.clean_ref("402-1234567-1234567") == "402-1234567-1234567"
    assert mr.clean_ref("SHEIN2026120400789") == "SHEIN2026120400789"
    assert mr.clean_ref("810293847566") == "810293847566"
    # find_refs captura la ref completa desde el asunto (ref sintética)
    refs, _n = mr.find_refs("tienda-demo", "Gracias por tu pedido ABC123/456",
                            "Gracias por tu pedido ABC123/456. Total: 30,14 EUR.")
    assert refs == ["ABC123/456"]


def test_build_messages_ref_con_barra():
    # integración: la ref con barra sale COMPLETA, no truncada (N16).
    body = ("Hola,\nGracias por tu pedido ABC123/456.\n"
            "1 x Producto demo\nTotal: 30,14 EUR\n")
    raw = mail("Gracias por tu pedido ABC123/456",
               "Tienda Demo <pedidos@tienda-demo.es>", "<td-slash@tienda-demo.es>",
               "Thu, 27 Nov 2026 10:00:00 +0100", body=body)
    msgs, drop = mr.build_messages(raw)
    assert drop is None and len(msgs) == 1
    assert msgs[0]["order_ref"] == "ABC123/456"
    # doble barra también
    body2 = "Pedido ABC/123/456 confirmado.\nTotal: 12,00 EUR\n"
    raw2 = mail("Tu pedido ABC/123/456", "Tienda Demo <pedidos@tienda-demo.es>",
                "<td-slash2@tienda-demo.es>", "Thu, 27 Nov 2026 10:00:00 +0100",
                body=body2)
    msgs2, drop2 = mr.build_messages(raw2)
    assert drop2 is None and len(msgs2) == 1
    assert msgs2[0]["order_ref"] == "ABC/123/456"


def test_fecha_con_barra_no_es_ref():
    # N17 (regresión de N16, Security, medio): al admitir '/' en clean_ref,
    # las fechas con barra ('12/05/2026') pasaban el filtro y se convertían
    # en refs de pedido → pedidos fantasma. El filtro de fecha con barra las
    # descarta; las refs legítimas con barra (N16) y las de otras tiendas se
    # conservan intactas.
    for fecha in ["12/05/2026", "2026-05-12", "1/2/2026", "01/02/2026",
                  "25/12/2026", "14/07/2026", "12/05/26", "2026/5/12"]:
        assert mr.clean_ref(fecha) == "", fecha
    # las refs con barra de N16 siguen saliendo
    assert mr.clean_ref("ABC123/456") == "ABC123/456"
    assert mr.clean_ref("ABC/123/456") == "ABC/123/456"
    # no-regresión: refs previas de otras tiendas (numérica, alfanumérica,
    # con guiones) intactas
    assert mr.clean_ref("402-1234567-1234567") == "402-1234567-1234567"
    assert mr.clean_ref("SHEIN2026120400789") == "SHEIN2026120400789"
    assert mr.clean_ref("810293847566") == "810293847566"
    assert mr.clean_ref("7654321") == "7654321"


def test_build_messages_fecha_con_barra_no_crea_pedido():
    # integración (N17): frases con fechas con barra NO crean pedido; se
    # descartan por no_order_ref en vez de crear una ref fantasma.
    frases = ["Tu pedido 12/05/2026 enviado", "Confirmado pedido 25/12/2026",
              "pedido nº 14/07/2026", "Pedido ref 01/02/2026"]
    for i, subj in enumerate(frases):
        body = f"Hola,\n{subj}.\n1 x Producto demo\nTotal: 30,14 EUR\n"
        raw = mail(subj, "Tienda Demo <pedidos@tienda-demo.es>",
                   f"<td-fecha-{i}@tienda-demo.es>",
                   "Thu, 27 Nov 2026 10:00:00 +0100", body=body)
        msgs, drop = mr.build_messages(raw)
        assert drop == "no_order_ref" and len(msgs) == 0, subj


def test_fecha_con_guiones_no_es_ref():
    # N17b: una fecha con guiones no es una ref de pedido. Mismo daño que la
    # de barra (N17): un pedido fantasma creado desde una fecha.
    fechas = ["12-05-2026", "2026-05-12", "1-2-2026", "01-02-2026",
              "25-12-2026", "12-05-26", "2026-1-4"]
    for f in fechas:
        assert mr.clean_ref(f) == "", f
    # find_refs sobre frases con fecha de guiones -> sin ref
    for subj in ["Tu pedido 12-05-2026 enviado", "Confirmado pedido 25-12-2026",
                 "pedido nº 14-07-2026"]:
        refs, n = mr.find_refs("tienda-demo", subj, "")
        assert refs == [] and n == 0, subj
    # no regresión: las refs legítimas siguen pasando intactas
    legit = ["402-1234567-1234567", "SHEIN2026120400789", "ABC123/456",
             "ABC/123/456", "810293847566", "7654321", "WX99887766"]
    for t in legit:
        assert mr.clean_ref(t) == t, t
    # amazon: 3 grupos de dígitos con guiones NO cae en el filtro de fecha
    assert mr.DATE_RE.fullmatch("402-1234567-1234567") is None
    refs, n = mr.find_refs("amazon", "Tu pedido 402-1234567-1234567 enviado", "")
    assert refs == ["402-1234567-1234567"] and n == 1


def test_build_messages_fecha_con_guiones_no_crea_pedido():
    # integración (N17b): frases con fechas con guiones NO crean pedido; se
    # descartan por no_order_ref en vez de crear una ref fantasma.
    frases = ["Tu pedido 12-05-2026 enviado", "Confirmado pedido 25-12-2026",
              "pedido nº 14-07-2026", "Pedido ref 01-02-2026"]
    for i, subj in enumerate(frases):
        body = f"Hola,\n{subj}.\n1 x Producto demo\nTotal: 30,14 EUR\n"
        raw = mail(subj, "Tienda Demo <pedidos@tienda-demo.es>",
                   f"<td-gfecha-{i}@tienda-demo.es>",
                   "Thu, 27 Nov 2026 10:00:00 +0100", body=body)
        msgs, drop = mr.build_messages(raw)
        assert drop == "no_order_ref" and len(msgs) == 0, subj


def test_norm_amount():
    assert mr.norm_amount("59,90") == 59.9
    assert mr.norm_amount("1.234,56") == 1234.56
    assert mr.norm_amount("1,234") is None          # ambiguo: no lo mandes
    assert mr.norm_amount("0") is None               # 0 no es un total real
    assert mr.norm_amount("150000000") is None       # tope numeric(10,2)
    assert mr.norm_amount("12,000.50") == 12000.5
    assert mr.norm_amount("59.90 €") == 59.9


def test_items_no_inventar():
    # sin líneas de artículo → sin items
    raw = mail("Tu pedido 402-1234567-1234567 ha sido enviado",
               "Amazon <cs@amazon.es>", "<n1@amazon.es>",
               "Fri, 04 Dec 2026 08:00:00 +0100",
               body="Pedido 402-1234567-1234567 enviado. Total: 20,00 €")
    msgs, _ = mr.build_messages(raw)
    assert "items" not in msgs[0]
    # con precios en la misma línea
    raw2 = mail("Pedido 301-2222222-3333333 confirmado", "Amazon <cs@amazon.es>",
                "<n2@amazon.es>", "Fri, 04 Dec 2026 08:00:00 +0100",
                body="Pedido 301-2222222-3333333\n2 x Teclado mecánico K220 - 24,99 €\n"
                     "1 x Ratón inalámbrico M185 - 9,99 €\nTotal: 59,97 €")
    msgs2, _ = mr.build_messages(raw2)
    its = {i["name"]: i for i in msgs2[0]["items"]}
    assert its["Teclado mecánico K220"]["quantity"] == 2
    assert its["Teclado mecánico K220"]["unit_price"] == 24.99
    assert its["Ratón inalámbrico M185"]["unit_price"] == 9.99


def test_total_prioridad_pagado_sobre_carrito():
    # 'Total precios:' sin cifra NO genera candidato; el pagado manda sobre
    # el carrito y sobre el total simple.
    body = ("Total precios:\nTotal carrito: 5.91 EUR\n"
            "Otros cargos: 0.0 EUR\nGastos de envío: 4.95 EUR\n"
            "Total pagado: 10.86 EUR\n")
    assert mr._extract_total(body) == 10.86
    # pagado > total del pedido
    assert mr._extract_total("Total del pedido: 5.91 EUR\nTotal pagado: 10.86 EUR") == 10.86
    # pagado > total simple
    assert mr._extract_total("Total: 20.00 EUR\nTotal pagado: 10.86 EUR") == 10.86
    # total simple > carrito
    assert mr._extract_total("Total carrito: 7.50 EUR\nTotal: 9.99 EUR") == 9.99
    # carrito como último recurso cuando no hay nada mejor
    assert mr._extract_total("Total carrito: 7.50 EUR") == 7.5
    # todo en una línea: la prioridad (rank) salva el pagado
    assert mr._extract_total(
        "Total precios: Total carrito: 5.91 EUR Total pagado: 10.86 EUR") == 10.86


def test_item_inverso_y_regresiones():
    # orden inverso 'Nombre xN | precio' (cantidad después del nombre)
    assert mr._items_generic("Bola árbol Navidad redonda x1 | 5.91 EUR") == [
        {"name": "Bola árbol Navidad redonda", "quantity": 1, "unit_price": 5.91}]
    # 'Nombre xN' sin precio
    assert mr._items_generic("Fundas de silicona x3") == [
        {"name": "Fundas de silicona", "quantity": 3}]
    # regresión: orden directo con precio en EUR (antes el precio se comía en el nombre)
    assert mr._items_generic("2 x Calcetines - 5.99 EUR") == [
        {"name": "Calcetines", "quantity": 2, "unit_price": 5.99}]
    # regresión: orden directo sin precio
    assert mr._items_generic("3 x Funda") == [{"name": "Funda", "quantity": 3}]
    # regresión: Amazon importe único (artículo sin precio + total → un item)
    assert mr._items_generic("1 x Auriculares Bluetooth\nTotal: 59,90 €") == [
        {"name": "Auriculares Bluetooth", "quantity": 1}]


def test_tienda_regalos_total_pagado_e_item_inverso():
    # caso de tienda de regalos promocionales con tienda y ref sintéticas:
    # importe PAGADO (no el carrito) y artículo en orden inverso 'Nombre xN | precio'.
    body = ("Pedido WX99887766 confirmado.\n"
            "Bola árbol Navidad redonda x1 | 5.91 EUR\n"
            "Total precios:\n"
            "Total carrito: 5.91 EUR\n"
            "Otros cargos: 0.0 EUR\n"
            "Gastos de envío: 4.95 EUR\n"
            "Total pagado: 10.86 EUR\n")
    raw = mail("Confirmación de pedido WX99887766",
               "Tienda Demo <pedidos@tienda-demo.es>", "<td-1@tienda-demo.es>",
               "Wed, 02 Dec 2026 12:00:00 +0100", body=body)
    msgs, drop = mr.build_messages(raw)
    assert drop is None
    m = msgs[0]
    assert m["store"] == "tienda-demo"
    assert m["order_ref"] == "WX99887766"
    assert m["total"] == 10.86          # pagado, no el carrito (5.91)
    assert m["items"] == [{"name": "Bola árbol Navidad redonda",
                           "quantity": 1, "unit_price": 5.91}]


def test_tienda_regalos_precio_en_linea_siguiente_nbsp():
    # patrón exacto del correo real (tienda y ref sintéticas): el precio NO va
    # en la línea del nombre sino en la siguiente, tras '|' y con NBSP:
    # 'Nombre x1   | \n5.91\xa0EUR'. El NBSP se normaliza a espacio y el item
    # sale con precio; 'Total carrito: 5.91' no debe generar item falso y el
    # importe sigue siendo el PAGADO (10.86), no el carrito.
    body = ("Pedido WX99887777 confirmado.\n"
            "Bola árbol Navidad redonda x1   | \n5.91\xa0EUR\n"
            "Total precios:\n"
            "Total carrito: 5.91 EUR\n"
            "Otros cargos: 0.0 EUR\n"
            "Gastos de envío: 4.95 EUR\n"
            "Total pagado: 10.86 EUR\n")
    raw = mail("Confirmación de pedido WX99887777",
               "Tienda Demo <pedidos@tienda-demo.es>", "<td-2@tienda-demo.es>",
               "Wed, 02 Dec 2026 12:00:00 +0100", body=body)
    msgs, drop = mr.build_messages(raw)
    assert drop is None
    m = msgs[0]
    assert m["store"] == "tienda-demo"
    assert m["order_ref"] == "WX99887777"
    assert m["total"] == 10.86          # pagado, no el carrito (5.91)
    assert m["items"] == [{"name": "Bola árbol Navidad redonda",
                           "quantity": 1, "unit_price": 5.91}]
    assert not any("carrito" in i["name"].lower() for i in m["items"])


def test_sheinnotice_mapea_a_shein():
    # caso real visto en el buzón: SHEIN envía desde sheinnotice.com
    body = "Número de pedido: GSO9ZZ0000ZZZ01\nTu pedido ha sido enviado"
    raw = mail("Tu pedido SHEIN ha sido enviado", "SHEIN <noreply@sheinnotice.com>",
               "<sn-1@sheinnotice.com>", "Mon, 30 Nov 2026 21:07:32 -0800", body=body)
    msgs, drop = mr.build_messages(raw)
    assert drop is None
    assert msgs[0]["store"] == "shein"
    assert msgs[0]["order_ref"] == "GSO9ZZ0000ZZZ01"
    assert msgs[0]["status"] == "shipped"


def test_amazon_items_desde_asunto_real():
    raw = mail('Entregado: “Percha decorativa MODELO90”',
               "Amazon <confirmar-envio@amazon.es>", "<am-q@amazon.es>",
               "Fri, 04 Dec 2026 09:00:00 +0100",
               body="Tu pedido 305-9876543-1234567 ha sido entregado")
    msgs, drop = mr.build_messages(raw)
    assert drop is None
    assert msgs[0]["status"] == "delivered"
    assert msgs[0]["items"] and "Percha decorativa" in msgs[0]["items"][0]["name"]
    assert msgs[0]["items"][0]["quantity"] == 1


def test_ecoscooting_descartado_y_amazon_rescatado():
    # caso real: ecoscooting con su shipment-id de 18 dígitos → fuera
    raw = mail("¡En camino! Tu pedido está en tránsito - 999900001111222233",
               "Ecoscooting <noreply@service.ecoscooting.com>",
               "<eco-1@ecoscooting.com>", "Fri, 04 Dec 2026 08:00:00 +0100",
               body="Envío 999900001111222233 en tránsito. Sigue tu paquete en "
                    "https://tracking.ecoscooting.com/999900001111222233")
    msgs, drop = mr.build_messages(raw)
    assert msgs == [] and drop == "carrier_notice"
    # un aviso de GLS que SÍ trae el pedido de Amazon identificable: entra
    raw2 = mail("Tu paquete está en reparto", "GLS <tracking@gls-spain.es>",
                "<gls-2@gls.es>", "Fri, 04 Dec 2026 10:00:00 +0100",
                body="Entrega hoy para tu pedido Amazon 402-5555555-5555555. "
                     "Número de seguimiento: GS123456789ES")
    msgs2, drop2 = mr.build_messages(raw2)
    assert drop2 is None and msgs2[0]["store"] == "amazon"
    assert msgs2[0]["order_ref"] == "402-5555555-5555555"
    assert msgs2[0]["status"] == "out_for_delivery"


def test_asunto_acabado_en_pedido_no_devora_cuerpo():
    # QA repro (a): asunto termina en 'pedidos' + 3 refs reales → digest
    # (con subject+body concatenados, el separador del patrón se comía la
    # primera palabra del cuerpo y solo veía 2 refs → #1/#2 desplazados)
    raw = mail("Confirmación de pedidos", "Temu <news@temu.com>",
               "<qa-a@temu.com>", "Fri, 04 Dec 2026 09:00:00 +0100",
               body="pedido 10203040\npedido 50607080\npedido 90909192")
    msgs, drop = mr.build_messages(raw)
    assert msgs == [] and drop == "digest"
    # QA repro (b): asunto terminado en 'pedido' + ref en la primera línea
    raw2 = mail("Sobre tu pedido", "Temu <news@temu.com>",
                "<qa-b@temu.com>", "Fri, 04 Dec 2026 09:00:00 +0100",
                body="pedido 149202457782234 enviado")
    msgs2, drop2 = mr.build_messages(raw2)
    assert drop2 is None and len(msgs2) == 1
    assert msgs2[0]["order_ref"] == "149202457782234"
    # 3 refs con asunto acabado en 'pedidos' → digest (caso pedido por QA)
    refs = [10203040, 50607080, 90909192]
    for perm in (refs, refs[::-1], [refs[1], refs[2], refs[0]]):
        raw3 = mail("Tus pedidos", "Temu <news@temu.com>",
                    f"<qa-c{perm[0]}@temu.com>", "Fri, 04 Dec 2026 09:00:00 +0100",
                    body="\n".join(f"pedido {r} enviado" for r in perm))
        msgs3, drop3 = mr.build_messages(raw3)
        assert drop3 == "digest", f"{perm}: {drop3}"


def test_ref_ysabelmora_7_digitos():
    # QA menor 1: '7654321' es una ref sintética de tienda nueva; el mínimo de
    # números sueltos baja a 6, con la corroboración intacta
    raw = mail("Confirmación de tu pedido 7654321",
               "ysabelmora <shop@ysabelmora.com>", "<ym-1@ysabelmora.com>",
               "Fri, 04 Dec 2026 09:00:00 +0100",
               body="Gracias por tu pedido 7654321. Total 92,00 €")
    msgs, drop = mr.build_messages(raw)
    assert drop is None and msgs[0]["order_ref"] == "7654321"
    assert msgs[0]["total"] == 92.0
    assert mr.clean_ref("7654321") == "7654321"
    assert mr.clean_ref("12345") == ""          # 5 dígitos: sigue basura
    assert mr.clean_ref("12-345") == ""         # medida con separador <8
    assert mr.clean_ref("2026") == ""


def test_root_domain_todos_los_niveles():
    # QA menor 2
    assert mr._root_domain("x.e.tiffosi.com") == "tiffosi"
    assert mr._root_domain("mail.tiffosi.com") == "tiffosi"
    assert mr._root_domain("tiffosi.com") == "tiffosi"
    assert mr._root_domain("www.shein.co.uk") == "shein"
    assert mr._root_domain("a.b.service.ecoscooting.com") == "ecoscooting"


def test_norm_amount_igual_que_la_app():
    # QA menor 3: nada que /api/ingest fuera a rechazar o malinterpretar
    assert mr.norm_amount("21.900") is None      # ambiguo, igual que parse_money
    assert mr.norm_amount("1e308") is None
    assert mr.norm_amount("1,234") is None
    assert mr.norm_amount("59,90") == 59.9
    assert mr.norm_amount("1.234,56") == 1234.56
    assert mr.norm_amount("1,234.56") == 1234.56
    assert mr.norm_amount("100000000") is None   # fuera de numeric(10,2)
    assert mr.norm_amount("99999999.99") == 99999999.99


def test_from_con_arroba_en_display_name():
    # QA menor 4: el '@' del nombre no debe desviar el dominio
    raw = mail("Tu pedido 402-1234567-1234567 enviado",
               "ofertas@hoy <news@temu.com>", "<at-1@temu.com>",
               "Fri, 04 Dec 2026 09:00:00 +0100",
               body="Pedido 402-1234567-1234567 en camino")
    msgs, drop = mr.build_messages(raw)
    assert drop is None and msgs[0]["store"] == "temu"


def test_tienda_nueva_sin_auth_descartada():
    # QA menor 5: §5.1 alineado con el contrato — dominio no listado sin
    # Authentication-Results visibles no pasa
    raw = mail("Confirmación de pedido GC99887766",
               "GrandCity <pedidos@grandcity.es>", "<gc-noauth@grandcity.es>",
               "Wed, 02 Dec 2026 12:00:00 +0100",
               body="Gracias por tu pedido. Pedido GC99887766", auth="")
    msgs, drop = mr.build_messages(raw)
    assert msgs == [] and drop == "no_auth"


def test_restore_unseen_mira_returncode():
    # Security 2: sin himalaya (contenedor de tests) o con cuenta/carpeta
    # inexistentes no puede decir éxito: tiene que devolver False para que
    # el resumen cuente 'seen-sin-restaurar'
    assert mr.restore_unseen("cuenta-inexistente-zz", "NOEXISTE-9", 999999) is False


def test_default_accounts_desde_entorno():
    # Security 1: los nombres reales de cuenta no viven en el repo
    import os
    saved = os.environ.get("MAIL_ACCOUNTS")
    try:
        os.environ["MAIL_ACCOUNTS"] = "cuenta-a, cuenta-b"
        assert mr._default_accounts() == ["cuenta-a", "cuenta-b"]
        os.environ["MAIL_ACCOUNTS"] = ""
        assert mr._default_accounts() == ["personal", "work"]
    finally:
        if saved is None:
            os.environ.pop("MAIL_ACCOUNTS", None)
        else:
            os.environ["MAIL_ACCOUNTS"] = saved


def test_dry_run_sin_red(monkeypatch, capsys, tmp_path):
    raws = {"1": AMZ_OK}
    restored = []
    monkeypatch.setattr(mr, "list_ids",
                        lambda a, f, s: [(1, False), (2, True), (3, False)])
    monkeypatch.setattr(mr, "fetch_raw",
                        lambda a, f, e: raws.get(str(e)))
    monkeypatch.setattr(mr, "restore_unseen",
                        lambda a, f, e: restored.append(e) or True)
    monkeypatch.setattr(mr.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("red!")))
    rc = mr.main(["--dry-run", "--account", "gmail",
                  "--state", str(tmp_path / "st.json")])
    assert rc == 0
    out = capsys.readouterr().out
    assert "402-1234567-1234567" in out
    assert "leídos=3" in out
    assert not (tmp_path / "st.json").exists()   # dry-run no avanza cursor
    # export marca leídos (M1): se restaura solo en los que eran unread
    assert restored == [1, 3]


def test_re_dos_se_acota_tiempo():
    """Security B1: 20.000 <style> sin cerrar + 1 MB no debe explotar.
    El regex con backtracking tardaba >300 s; ahora acotado."""
    import time
    html = ("<html><head>" + "<style>" * 20000 + "x" * 1_000_000
            + "</head><body>pedido 305-1111111-1111111</body></html>")
    raw = mail("Tu pedido 305-1111111-1111111 enviado", "Amazon <cs@amazon.es>",
               "<redos@amazon.es>", "Fri, 04 Dec 2026 09:00:00 +0100", html=html)
    t0 = time.perf_counter()
    msgs, drop = mr.build_messages(raw)
    dt = time.perf_counter() - t0
    assert dt < 2.0, f"build_messages tardó {dt:.2f} s (posible ReDoS)"
    assert drop is None and msgs[0]["order_ref"] == "305-1111111-1111111"
    # miles de líneas vacías con anclajes ^$ tampoco (segundo caso medido)
    s2 = "\n" * 100_000 + "1 x " + "z" * 500_000
    t0 = time.perf_counter()
    mr.build_messages(mail("Pedido 402-1111111-1111111 en camino",
                           "Amazon <cs@amazon.es>", "<redos2@amazon.es>",
                           "Fri, 04 Dec 2026 09:00:00 +0100",
                           html="<html><body>" + s2 + "</body></html>"))
    assert time.perf_counter() - t0 < 2.0


def test_strip_html_bloques_y_comentarios():
    t = mr._strip_html('<p>hola</p><style type="x">.no{color:red}</style>'
                       '<script>var Tampoco = 1;</script><!-- 12345699 --><b>adiós</b>')
    assert "no{color" not in t and "Tampoco" not in t and "12345699" not in t
    assert "hola" in t and "adiós" in t


# ---------------------------------------------------------- cola de espera LLM

SIN_TOTAL = mail(
    "Confirmación de pedido QW123456789",
    "Tienda Demo <pedidos@tienda-demo.es>", "<q-1@tienda-demo.es>",
    "Wed, 02 Dec 2026 12:00:00 +0100",
    body="Pedido QW123456789 confirmado.\n"
         "Bola árbol Navidad redonda x1 | 5.91 EUR\n")

SIN_ITEMS = mail(
    "Tu pedido ha sido enviado", "Temu <order-noreply@temu.com>",
    "<q-2@temu.com>", "Thu, 03 Dec 2026 20:00:00 +0100",
    body="Pedido TM20261201987654 enviado. Total: 15,98 €")

# N11: aviso de envío (status extraído, sin importe por naturaleza) → se
# postea tal cual, no se encola.
AVISO_ENVIO = mail(
    "Enviado: tu pedido TM20261201987654", "Temu <order-noreply@temu.com>",
    "<aviso-envio@temu.com>", "Fri, 04 Dec 2026 08:00:00 +0100",
    body="Tu pedido TM20261201987654 ha sido enviado.\n"
         "Transportista: SEUR\nNúmero de seguimiento: SEU123456789ES\n")

# N11: confirmación de pedido sin status, sin importe ni items → se encola.
CONF_SIN_STATUS = mail(
    "Confirmación de pedido QW555444333",
    "Tienda Demo <pedidos@tienda-demo.es>", "<conf-sin-status@tienda-demo.es>",
    "Fri, 04 Dec 2026 09:00:00 +0100",
    body="Pedido QW555444333 registrado.\n")


def _ok_res(msgs):
    """Respuesta de ingest que CONFIRMA cada mensaje (N13): el script solo
    da por posteado un mensaje si el servidor devuelve created/updated/
    unchanged."""
    return {"results": [{"message_id": m.get("message_id"),
                         "order_id": 1,
                         "action": "created"} for m in msgs]}


def _fake_run(monkeypatch, tmp_path, raws, extra=(), related=None, check=None):
    """main() con himalaya y HTTP falsos; devuelve (rc, mensajes posteados).

    related: override de find_related para N18 (búsqueda de correos
    relacionados). Default [] — ningún test lanza himalaya real.
    check: override de _fetch_order_complete (N18c): callable
    (base, store, ref, oid) -> True/False/None. Default False (incompleto)."""
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "list_ids",
                        lambda a, f, s: [(int(i), False)
                                         for i in sorted(raws, key=int)])
    monkeypatch.setattr(mr, "fetch_raw", lambda a, f, e: raws.get(str(e)))
    monkeypatch.setattr(mr, "restore_unseen", lambda a, f, e: True)
    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setattr(mr, "find_related",
                        related if related is not None else lambda *a, **k: [])
    monkeypatch.setattr(mr, "_fetch_order_complete",
                        check if check is not None else lambda *a, **k: False)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    argv = ["--account", "cuenta-fake", "--state", str(tmp_path / "st.json"),
            "--pending", str(tmp_path / "pending.json")] + list(extra)
    return mr.main(argv), posted


def _seed_cola(tmp_path, raw, reason):
    """Entrada de cola real (build_messages + enqueue_pending) y la devuelve."""
    msgs, drop = mr.build_messages(raw)
    assert drop is None
    entries = mr.enqueue_pending([], msgs[0], reason, "texto de prueba")
    mr.save_pending(tmp_path / "pending.json", entries)
    return msgs[0]


def _run_apply(tmp_path, prop_dict):
    prop = tmp_path / "prop.json"
    prop.write_text(json.dumps(prop_dict))
    return mr.main(["--pending-apply", str(prop), "--account", "c",
                    "--pending", str(tmp_path / "pending.json")])


def test_cola_no_encola_completos(monkeypatch, tmp_path):
    # AMZ_OK trae total e items → se postea directo; la cola queda vacía
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": AMZ_OK})
    assert rc == 0 and len(posted) == 1
    assert posted[0]["total"] == 59.9 and posted[0]["items"]
    assert mr.load_pending(tmp_path / "pending.json") == []


def test_cola_encola_sin_importe(monkeypatch, tmp_path, capsys):
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": SIN_TOTAL})
    assert rc == 0 and posted == []            # todavía no se postea
    out = capsys.readouterr().out
    assert "en-cola" in out and "falta_importe" in out
    p = tmp_path / "pending.json"
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    e = mr.load_pending(p)[0]
    assert e["reason"] == "falta_importe"
    assert e["message_id"] == "<q-1@tienda-demo.es>"
    assert e["store"] == "tienda-demo" and e["order_ref"] == "QW123456789"
    assert e["intentos"] == 0 and e["queued_at"] and e["received_at"]
    assert "Bola árbol" in e["text"]
    assert len(e["text"]) <= mr.PENDING_TEXT_MAX


def test_cola_encola_sin_articulos(monkeypatch, tmp_path, capsys):
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": SIN_ITEMS})
    assert rc == 0 and posted == []
    assert "falta_articulos" in capsys.readouterr().out
    e = mr.load_pending(tmp_path / "pending.json")[0]
    assert e["reason"] == "falta_articulos"
    assert e["msg"]["total"] == 15.98          # el importe sí está


# ------------------------------------------------------------------ N11 avisos

def test_defer_reason_avisos_vs_confirmaciones():
    # N11 matriz unitaria: avisos de envío → no encolar; confirmaciones → encolar
    # (a) aviso con status/tracking/carrier o asunto de aviso, sin importe
    assert mr.defer_reason({"status": "shipped"}) is None
    assert mr.defer_reason({"status": "delivered"}) is None
    assert mr.defer_reason({"tracking_number": "T1"}) is None
    assert mr.defer_reason({"carrier": "SEUR"}) is None
    assert mr.defer_reason({"subject": "Paquete listo para recogida"}) is None
    assert mr.defer_reason({"subject": "Se han recogido los pedidos"}) is None
    # (b) confirmación sin status/importe/items → SÍ encolar
    assert mr.defer_reason(
        {"subject": "Confirmación de pedido QW1"}) == "falta_importe"
    # 'confirmed' no es aviso: es una confirmación de pedido
    assert mr.defer_reason({"status": "confirmed"}) == "falta_importe"
    # (c) total presente sin items → SÍ encolar (aunque sea un aviso)
    assert mr.defer_reason({"total": 10.0}) == "falta_articulos"
    assert mr.defer_reason({"status": "shipped", "total": 10.0}) == \
        "falta_articulos"
    # completo → se postea directo
    assert mr.defer_reason({"total": 10.0,
                            "items": [{"name": "x"}]}) is None


def test_aviso_envio_postea_y_encola_faltan_datos(monkeypatch, tmp_path):
    # N18: aviso de envío con ref, sin importe y con status → se postea tal
    # cual Y además se encola una entrada 'faltan_datos' para que el LLM
    # rellene el pedido (N11 lo postea pero no encolaba). Nunca se inventan
    # campos en el post.
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": AVISO_ENVIO})
    assert rc == 0
    assert len(posted) == 1
    assert posted[0]["message_id"] == "<aviso-envio@temu.com>"
    assert posted[0]["status"] == "shipped"
    assert posted[0]["order_ref"] == "TM20261201987654"
    assert "total" not in posted[0]
    assert "items" not in posted[0]
    # N18: la entrada 'faltan_datos' queda en la cola con su ref
    entries = mr.load_pending(tmp_path / "pending.json")
    assert len(entries) == 1
    assert entries[0]["reason"] == "faltan_datos"
    assert entries[0]["order_ref"] == "TM20261201987654"


def test_confirmacion_sin_status_encola(monkeypatch, tmp_path, capsys):
    # (b) confirmación sin status, sin importe ni items → SÍ se encola
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": CONF_SIN_STATUS})
    assert rc == 0 and posted == []
    out = capsys.readouterr().out
    assert "falta_importe" in out
    e = mr.load_pending(tmp_path / "pending.json")[0]
    assert e["reason"] == "falta_importe"
    assert "total" not in e["msg"]              # lo no extraído, vacío


def test_confirmacion_con_total_sin_items_encola(monkeypatch, tmp_path,
                                                 capsys):
    # (c) total presente sin items → SÍ se encola (falta_articulos)
    raw = mail(
        "Pedido QW666555444 confirmado",
        "Tienda Demo <pedidos@tienda-demo.es>", "<conf-total@tienda-demo.es>",
        "Fri, 04 Dec 2026 10:00:00 +0100",
        body="Pedido QW666555444 confirmado.\nTotal: 23,50 €\n")
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": raw})
    assert rc == 0 and posted == []
    assert "falta_articulos" in capsys.readouterr().out
    e = mr.load_pending(tmp_path / "pending.json")[0]
    assert e["reason"] == "falta_articulos"
    assert e["msg"]["total"] == 23.5


def test_reeval_cola_posta_avisos_que_ya_no_aplican(monkeypatch, tmp_path,
                                                    capsys):
    # (d) entrada vieja: aviso encolado como falta_importe antes de la regla
    # N11 → la reevaluación al cargar lo postea tal cual, lo saca y lo cuenta
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setattr(mr, "list_ids", lambda a, f, s: [])
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, AVISO_ENVIO, "falta_importe")   # entrada vieja
    assert mr.load_pending(tmp_path / "pending.json")
    rc = mr.main(["--account", "cuenta-fake",
                  "--state", str(tmp_path / "st.json"),
                  "--pending", str(tmp_path / "pending.json")])
    assert rc == 0
    assert len(posted) == 1
    assert posted[0]["message_id"] == m["message_id"]
    assert "total" not in posted[0]               # tal cual, sin inventar
    assert mr.load_pending(tmp_path / "pending.json") == []   # salió
    out = capsys.readouterr().out
    assert "reeval: posteados=1" in out and "fallidos=0" in out


def test_reeval_post_fallido_mantiene_entrada(monkeypatch, tmp_path, capsys):
    # (d') reevaluación con post fallido → la entrada se mantiene, cuenta como
    # 'fallido' y rc=0 (el timeout de 6 h la reintentará/postea tal cual)
    def fail_post(token, msgs):
        return None, "network_fail"

    monkeypatch.setattr(mr, "post_batch", fail_post)
    monkeypatch.setattr(mr, "list_ids", lambda a, f, s: [])
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, AVISO_ENVIO, "falta_importe")
    rc = mr.main(["--account", "cuenta-fake",
                  "--state", str(tmp_path / "st.json"),
                  "--pending", str(tmp_path / "pending.json")])
    assert rc == 0
    out = capsys.readouterr().out
    assert "reeval: posteados=0" in out and "fallidos=1" in out
    assert [e["message_id"] for e in
            mr.load_pending(tmp_path / "pending.json")] == [m["message_id"]]


def test_reeval_no_toca_entradas_que_siguen_aplican(monkeypatch, tmp_path,
                                                     capsys):
    # (e) SIN_TOTAL sigue siendo falta_importe (confirmación, no aviso) → la
    # reevaluación no lo toca; el resto del comportamiento no cambia
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setattr(mr, "list_ids", lambda a, f, s: [])
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")
    rc = mr.main(["--account", "cuenta-fake",
                  "--state", str(tmp_path / "st.json"),
                  "--pending", str(tmp_path / "pending.json")])
    assert rc == 0
    assert posted == []
    assert "reeval:" not in capsys.readouterr().out   # nada que contar
    assert [e["message_id"] for e in
            mr.load_pending(tmp_path / "pending.json")] == [m["message_id"]]


def test_no_defer_postea_directo(monkeypatch, tmp_path):
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": SIN_TOTAL},
                           extra=["--no-defer"])
    assert rc == 0 and len(posted) == 1
    assert mr.load_pending(tmp_path / "pending.json") == []


# ------------------------------------------------------------------ N12 entrega futura

def test_status_for_no_cuenta_entrega_futura_como_hecha():
    # N12: entrega prevista/estimada NO es entrega hecha — contarla como
    # 'delivered' convertía confirmaciones de pedido en avisos de estado
    assert mr.status_for("Tu pedido", "Su pedido será entregado entre el "
                         "martes 1 y el miércoles 2 de diciembre") \
        != "delivered"
    assert mr.status_for("Entrega estimada", "Tu pedido llega el lunes") \
        != "delivered"
    assert mr.status_for("Entrega prevista: 1-2 dic", "Gracias") \
        != "delivered"
    assert mr.status_for("Pedido", "se entregará en 48h") != "delivered"
    assert mr.status_for("Pedido", "tu pedido llegará el lunes") \
        != "delivered"
    assert mr.status_for("Pedido", "va a ser entregado la semana que viene") \
        != "delivered"
    assert mr.status_for("Pedido", "Your order will be delivered tomorrow") \
        != "delivered"
    assert mr.status_for("Pedido", "Estimated delivery: December 1") \
        != "delivered"
    assert mr.status_for("Pedido", "expected delivery date: Dec 2") \
        != "delivered"
    assert mr.status_for("Pedido", "is arriving tomorrow") != "delivered"
    # envío futuro tampoco cuenta como enviado
    assert mr.status_for("Pedido", "será enviado en cuanto se prepare") \
        != "shipped"


def test_status_for_entrega_pasada_sigue_contando():
    # 'entregado/delivered/has recibido' en pasado y sin 'será' delante
    # siguen contando como entrega/envío hechos (regresión N11)
    assert mr.status_for("Pedido entregado", "Tu pedido ha sido entregado") \
        == "delivered"
    assert mr.status_for("Tu pedido", "Has recibido tu pedido? ¡Cuéntanos!") \
        == "delivered"
    assert mr.status_for("Order delivered", "Your order has been delivered") \
        == "delivered"
    assert mr.status_for("Tu pedido ha sido enviado", "Ha salido") == "shipped"
    assert mr.status_for("Tu pedido va en camino", "On its way") == "shipped"


def test_status_for_out_for_delivery_es_aviso():
    # 'out for delivery' es aviso (en reparto), no entrega hecha
    assert mr.status_for("Tu pedido", "out for delivery — llega hoy") \
        == "out_for_delivery"
    assert mr.status_for("Tu paquete", "en reparto") == "out_for_delivery"
    assert mr.status_for("Tu pedido", "entrega hoy") == "out_for_delivery"
    assert mr._is_notice({"status": "out_for_delivery"}) is True


def test_status_for_negaciones_en_pasado_no_son_entrega():
    # N13b (Security): negaciones en pasado no cuentan como entrega hecha.
    # Antes 'no se ha entregado' casaba 'entregado' y salía 'delivered'.
    assert mr.status_for("Pedido", "no se ha entregado") is None
    assert mr.status_for("Pedido", "no ha sido entregado todavía") is None
    assert mr.status_for("Pedido", "no entregado") is None
    assert mr.status_for("Pedido", "tu pedido no se ha entregado todavía") is None
    assert mr.status_for("Pedido", "sin entregar") is None
    assert mr.status_for("Pedido", "pendiente de entrega") is None
    # N15: la errata 'no ha sid entregado' (sin la 'o' de 'sido') también se descuenta
    assert mr.status_for("Pedido", "no ha sid entregado") is None
    # Los positivos siguen contando como entrega hecha
    assert mr.status_for("Pedido", "ha sido entregado") == "delivered"
    assert mr.status_for("Pedido", "entregado el 3") == "delivered"
    # 'entrega fallida' no es entrega (ni lo era antes)
    assert mr.status_for("Pedido", "entrega fallida") is None


def test_is_notice_no_cuenta_entrega_futura_del_asunto():
    # N12: asunto de entrega prevista no es aviso (sin total va a la cola);
    # los asuntos en pasado siguen siendo avisos (N11 intacto)
    assert mr._is_notice({"subject": "Entrega estimada: 1-2 dic"}) is False
    assert mr._is_notice({"subject": "Tu pedido llegará el lunes"}) is False
    assert mr._is_notice({"subject": "Paquete listo para recogida"}) is True
    assert mr._is_notice({"subject": "Enviado: tu pedido"}) is True
    assert mr._is_notice({"subject": "Pedido entregado"}) is True
    assert mr._is_notice({"subject": "Out for delivery"}) is True


def test_defer_reason_entrega_futura_es_falta_importe():
    # entrega futura en el asunto → no es aviso → sin total, falta_importe
    assert mr.defer_reason({"subject": "Entrega estimada: 1-2 dic"}) \
        == "falta_importe"
    assert mr.defer_reason({"subject": "Tu pedido llegará el lunes"}) \
        == "falta_importe"
    # 'delivered' en pasado sigue siendo aviso → se postea tal cual
    assert mr.defer_reason({"status": "delivered"}) is None


def test_defer_falta_importe_con_entrega_futura(monkeypatch, tmp_path,
                                                capsys):
    # N12 reproducción: confirmación con entrega estimada y sin importe
    # extraíble → falta_importe (a la cola), no aviso posteado tal cual
    raw = mail(
        "Confirmación de pedido QW777888999",
        "Tienda Demo <pedidos@tienda-demo.es>", "<conf-futura@tienda-demo.es>",
        "Fri, 04 Dec 2026 09:00:00 +0100",
        body="Hola,\nHemos recibido tu pedido QW777888999.\n"
             "Entrega estimada: entre el martes 1 y el miércoles 2 de "
             "diciembre.\nSu pedido será entregado en ese plazo.\n")
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": raw})
    assert rc == 0 and posted == []          # no se postea como aviso
    assert "falta_importe" in capsys.readouterr().out
    e = mr.load_pending(tmp_path / "pending.json")[0]
    assert e["reason"] == "falta_importe"
    assert "total" not in e["msg"]           # nunca se inventa el importe


def test_dry_run_no_escribe_cola(monkeypatch, tmp_path):
    monkeypatch.setattr(mr, "list_ids", lambda a, f, s: [(1, False)])
    monkeypatch.setattr(mr, "fetch_raw", lambda a, f, e: SIN_TOTAL)
    monkeypatch.setattr(mr, "restore_unseen", lambda a, f, e: True)
    monkeypatch.setattr(mr.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("red!")))
    rc = mr.main(["--dry-run", "--account", "c",
                  "--state", str(tmp_path / "s.json"),
                  "--pending", str(tmp_path / "pending.json")])
    assert rc == 0
    assert not (tmp_path / "pending.json").exists()   # dry-run no toca la cola


def test_pending_apply_valido_postea_y_vacia(monkeypatch, tmp_path, capsys):
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")
    rc = _run_apply(tmp_path, {"message_id": m["message_id"], "total": 10.86})
    assert rc == 0
    assert len(posted) == 1
    assert posted[0]["total"] == 10.86
    assert posted[0]["store"] == "tienda-demo"
    assert posted[0]["order_ref"] == "QW123456789"
    assert mr.load_pending(tmp_path / "pending.json") == []  # sale de la cola
    assert "posted" in capsys.readouterr().out


def test_pending_apply_items_mapea_unit_price(monkeypatch, tmp_path):
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, SIN_ITEMS, "falta_articulos")
    rc = _run_apply(tmp_path, {"message_id": m["message_id"],
                               "items": [{"name": "Calcetines deportivos",
                                          "quantity": 2, "price": 7.99}]})
    assert rc == 0
    assert posted[0]["items"] == [{"name": "Calcetines deportivos",
                                   "quantity": 2, "unit_price": 7.99}]
    assert posted[0]["total"] == 15.98         # el msg original se conserva


def test_pending_apply_rechaza_totales_malos(monkeypatch, tmp_path):
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    for bad in (-5, 0, float("nan"), 1e308, "abc", None, True):
        m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")
        rc = _run_apply(tmp_path, {"message_id": m["message_id"],
                                   "total": bad})
        assert rc == 1, bad
        assert posted == []
        e = mr.load_pending(tmp_path / "pending.json")[0]
        assert e["intentos"] == 1              # se queda y suma intento


def test_pending_apply_rechaza_items_malos(monkeypatch, tmp_path):
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    bad_cases = [
        [{"name": "X", "quantity": 0}],
        [{"name": "X", "quantity": 100}],
        [{"quantity": 1}],
        [{"name": "", "quantity": 1}],
        [{"name": "X", "quantity": 1, "price": "abc"}],
        [{"name": "x" * 301, "quantity": 1}],
        [{"name": f"i{i}", "quantity": 1} for i in range(21)],
        [],
    ]
    for items in bad_cases:
        m = _seed_cola(tmp_path, SIN_ITEMS, "falta_articulos")
        rc = _run_apply(tmp_path, {"message_id": m["message_id"],
                                   "items": items})
        assert rc == 1
        assert posted == []
        e = mr.load_pending(tmp_path / "pending.json")[0]
        assert e["intentos"] == 1


def test_pending_apply_mid_desconocido_o_propuesta_vacia(monkeypatch, tmp_path):
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")
    mid = m["message_id"]
    for prop in ({"message_id": "<otra@x.es>", "total": 10.0},
                 {"message_id": mid},
                 {"total": 10.0}):
        assert _run_apply(tmp_path, prop) == 1
        assert posted == []
    e = mr.load_pending(tmp_path / "pending.json")[0]
    assert e["intentos"] == 1                  # solo la propuesta vacía cuenta


def test_pending_apply_tres_intentos_postea_tal_cual(monkeypatch, tmp_path):
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")
    mid = m["message_id"]
    assert _run_apply(tmp_path, {"message_id": mid, "total": -5}) == 1
    assert _run_apply(tmp_path, {"message_id": mid, "total": -5}) == 1
    assert _run_apply(tmp_path, {"message_id": mid, "total": -5}) == 0
    assert len(posted) == 1
    assert "total" not in posted[0]            # se postea sin el campo fallón
    assert mr.load_pending(tmp_path / "pending.json") == []


def test_pending_timeout_postea_solo_mayores_de_6h(monkeypatch, tmp_path):
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    msgs1, d1 = mr.build_messages(SIN_TOTAL)
    msgs2, d2 = mr.build_messages(SIN_ITEMS)
    assert d1 is None and d2 is None
    entries = mr.enqueue_pending([], msgs1[0], "falta_importe", "t1")
    mr.enqueue_pending(entries, msgs2[0], "falta_articulos", "t2")
    mr.save_pending(tmp_path / "pending.json", entries)
    # envejecer la primera 7 h; la segunda queda reciente
    entries = mr.load_pending(tmp_path / "pending.json")
    entries[0]["queued_at"] = (datetime.now(timezone.utc)
                               - timedelta(hours=7)).isoformat()
    mr.save_pending(tmp_path / "pending.json", entries)
    rc = mr.main(["--pending-timeout", "--account", "c",
                  "--pending", str(tmp_path / "pending.json")])
    assert rc == 0
    assert len(posted) == 1
    assert posted[0]["message_id"] == msgs1[0]["message_id"]
    assert "total" not in posted[0]            # se postea tal cual
    restantes = mr.load_pending(tmp_path / "pending.json")
    assert len(restantes) == 1
    assert restantes[0]["message_id"] == msgs2[0]["message_id"]


def test_cola_no_poda_al_cargar_y_tope_50(monkeypatch, tmp_path):
    # N8: una entrada de 25 h sobrevive al load — no desaparece antes de que
    # el timeout la postee o la cuente como perdida
    p = tmp_path / "pending.json"
    now = time.time()
    fresh = {"message_id": "<nueva@x.es>", "store": "x", "order_ref": "123456",
             "received_at": "2026-12-04T00:00:00+00:00", "subject": "s",
             "text": "", "intentos": 0, "reason": "falta_importe", "msg": {},
             "queued_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat()}
    old = dict(fresh, message_id="<vieja@x.es>",
               queued_at=datetime.fromtimestamp(now - 25 * 3600,
                                                tz=timezone.utc).isoformat())
    mr.save_pending(p, [old, fresh])
    entries = mr.load_pending(p)
    assert {e["message_id"] for e in entries} == {"<nueva@x.es>",
                                                  "<vieja@x.es>"}
    # el tope 50 se aplica en el enqueue (load/save ya no podan)
    entries = []
    for i in range(55):
        entries = mr.enqueue_pending(
            entries, {"message_id": f"<m{i}@x.es>", "store": "x",
                      "order_ref": str(i),
                      "received_at": "2026-12-04T00:00:00+00:00"},
            "falta_importe", "")
    assert len(entries) == 50
    assert entries[-1]["message_id"] == "<m54@x.es>"   # se queda la más nueva
    assert entries[0]["message_id"] == "<m5@x.es>"


def test_timeout_automatico_25h_se_postea(monkeypatch, tmp_path, capsys):
    # N8: run normal con una entrada de 25 h en la cola → se postea tal cual
    # al inicio del run; no desaparece sin postearse
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setattr(mr, "list_ids", lambda a, f, s: [])
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")
    entries = mr.load_pending(tmp_path / "pending.json")
    entries[0]["queued_at"] = (datetime.now(timezone.utc)
                               - timedelta(hours=25)).isoformat()
    mr.save_pending(tmp_path / "pending.json", entries)
    rc = mr.main(["--account", "c", "--state", str(tmp_path / "st.json"),
                  "--pending", str(tmp_path / "pending.json")])
    assert rc == 0
    assert len(posted) == 1
    assert posted[0]["message_id"] == m["message_id"]
    assert "total" not in posted[0]            # se postea tal cual
    assert mr.load_pending(tmp_path / "pending.json") == []
    out = capsys.readouterr().out
    assert "timeout: posteados=1" in out


def test_timeout_25h_post_fallido_cuenta_como_perdida(monkeypatch, tmp_path,
                                                     capsys):
    # N8: >24 h y no poder postearse → cuenta como 'perdida' en el resumen,
    # rc≠0 y la entrada NO se borra en silencio
    def fake_post(token, msgs):
        return None, "network_fail"

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setattr(mr, "list_ids", lambda a, f, s: [])
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")
    entries = mr.load_pending(tmp_path / "pending.json")
    entries[0]["queued_at"] = (datetime.now(timezone.utc)
                               - timedelta(hours=25)).isoformat()
    mr.save_pending(tmp_path / "pending.json", entries)
    rc = mr.main(["--account", "c", "--state", str(tmp_path / "st.json"),
                  "--pending", str(tmp_path / "pending.json")])
    assert rc == 1                              # perdida → rc≠0
    out = capsys.readouterr().out
    assert "perdidas=1" in out
    # la entrada se mantiene en la cola hasta resolverla
    assert [e["message_id"]
            for e in mr.load_pending(tmp_path / "pending.json")] == \
        [m["message_id"]]


def test_timeout_subcomando_25h_fallido_rc1(monkeypatch, tmp_path, capsys):
    # --pending-timeout sigue el mismo criterio: perdida → rc≠0
    def fake_post(token, msgs):
        return None, "http400"

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    entries = [{"message_id": "<v@x.es>", "store": "x", "order_ref": "1",
                "received_at": "2026-12-04T00:00:00+00:00", "text": "",
                "intentos": 0, "reason": "falta_importe", "msg": {},
                "queued_at": (datetime.now(timezone.utc)
                              - timedelta(hours=25)).isoformat()}]
    mr.save_pending(tmp_path / "pending.json", entries)
    rc = mr.main(["--pending-timeout", "--account", "c",
                  "--pending", str(tmp_path / "pending.json")])
    assert rc == 1
    assert "perdidas=1" in capsys.readouterr().out


def test_validate_proposal_enteros_enormes_no_reventan():
    # N9: enteros JSON enormes (10^400) se rechazan, no revientan float()
    entry = {"message_id": "<g@x.es>", "msg": {"store": "x"}}
    msg, err = mr.validate_proposal(
        entry, {"message_id": "<g@x.es>", "total": 10 ** 400})
    assert msg is None and err and "total" in err
    msg, err = mr.validate_proposal(
        entry, {"message_id": "<g@x.es>",
                "items": [{"name": "X", "quantity": 10 ** 400}]})
    assert msg is None and err and "items" in err
    msg, err = mr.validate_proposal(
        entry, {"message_id": "<g@x.es>",
                "items": [{"name": "X", "quantity": 1, "price": 10 ** 400}]})
    assert msg is None and err and "items" in err
    msg, err = mr.validate_proposal(
        entry, {"message_id": "<g@x.es>", "total": float("1e400")})
    assert msg is None and err and "total" in err   # inf → no finito


def test_pending_apply_entero_enorme_rechaza_sin_reventar(monkeypatch,
                                                          tmp_path):
    # N9 integración: propuesta con total 10^400 → rechazada, suma intento
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")
    rc = _run_apply(tmp_path, {"message_id": m["message_id"],
                               "total": 10 ** 400})
    assert rc == 1
    assert posted == []
    e = mr.load_pending(tmp_path / "pending.json")[0]
    assert e["intentos"] == 1


def _cap_msg(i):
    return {"message_id": f"<cap-{i}@x.es>", "store": "tienda-demo",
            "order_ref": f"QW{100000000 + i}",
            "received_at": "2026-12-04T00:00:00+00:00"}


def test_cap_cola_api_sano_postea_la_mas_vieja():
    # N10: cola llena (50) + correo nuevo → la más vieja se postea tal cual
    # y sale de la cola; contador cap posteados; nunca descarte silencioso
    posted = []

    def fake_post(msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    entries = []
    for i in range(50):
        entries = mr.enqueue_pending(entries, _cap_msg(i),
                                     "falta_importe", "texto")
    assert len(entries) == 50
    cap = {"posteados": [], "perdidas": []}
    entries = mr.enqueue_pending(entries, _cap_msg(50), "falta_importe",
                                 "texto", post_fn=fake_post, cap_stats=cap)
    assert len(entries) == 50
    mids = {e["message_id"] for e in entries}
    assert "<cap-0@x.es>" not in mids          # la más vieja fuera
    assert "<cap-50@x.es>" in mids             # el nuevo dentro
    assert cap == {"posteados": ["<cap-0@x.es>"], "perdidas": []}
    assert len(posted) == 1
    assert posted[0]["message_id"] == "<cap-0@x.es>"
    assert "total" not in posted[0]            # tal cual, sin campos inventados


def test_cap_cola_api_caido_cuenta_perdida():
    # N10: post falla → la entrada se retira para liberar hueco pero cuenta
    # como 'perdida' (rc≠0 aguas arriba); no desaparece sin contarse
    def fail_post(msgs):
        return None, "network_fail"

    entries = []
    for i in range(50):
        entries = mr.enqueue_pending(entries, _cap_msg(i),
                                     "falta_importe", "texto")
    cap = {"posteados": [], "perdidas": []}
    entries = mr.enqueue_pending(entries, _cap_msg(50), "falta_importe",
                                 "texto", post_fn=fail_post, cap_stats=cap)
    assert len(entries) == 50
    mids = {e["message_id"] for e in entries}
    assert "<cap-0@x.es>" not in mids
    assert "<cap-50@x.es>" in mids
    assert cap == {"posteados": [], "perdidas": ["<cap-0@x.es>"]}


def _cap_raws(n):
    """n correos aplazables distintos (tienda-demo, falta importe).
    Las ids IMAP empiezan en 1: run() salta eid <= last_uid (inicial 0)."""
    return {str(i + 1): mail(
        f"Confirmación de pedido QW{100000000 + i}",
        "Tienda Demo <pedidos@tienda-demo.es>", f"<cap-{i}@tienda-demo.es>",
        "Wed, 02 Dec 2026 12:00:00 +0100",
        body=f"Pedido QW{100000000 + i} confirmado.\n"
             "Bola árbol Navidad redonda x1 | 5.91 EUR\n")
        for i in range(n)}


def test_run_cap_51_api_caido_rc1_y_contador(monkeypatch, tmp_path, capsys):
    # N10 end-to-end: 51 correos aplazados + API caído → la más vieja no
    # desaparece sin contarse: 'cap: posteados=0 perdidas=1' y rc=1; el
    # resumen solo imprime contadores, nunca texto de correo
    raws = _cap_raws(51)

    def fail_post(token, msgs):
        return None, "network_fail"

    monkeypatch.setattr(mr, "post_batch", fail_post)
    monkeypatch.setattr(mr, "list_ids",
                        lambda a, f, s: [(int(i), False) for i in raws])
    monkeypatch.setattr(mr, "fetch_raw", lambda a, f, e: raws.get(str(e)))
    monkeypatch.setattr(mr, "restore_unseen", lambda a, f, e: True)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    rc = mr.main(["--account", "cuenta-fake", "--state", str(tmp_path / "st.json"),
                  "--pending", str(tmp_path / "pending.json")])
    out = capsys.readouterr().out
    assert rc == 1                             # perdida del tope → rc≠0
    assert "cap: posteados=0 perdidas=1" in out
    assert "Pedido QW" not in out              # sin texto de correo
    entries = mr.load_pending(tmp_path / "pending.json")
    assert len(entries) == 50
    mids = {e["message_id"] for e in entries}
    assert "<cap-0@tienda-demo.es>" not in mids
    assert "<cap-50@tienda-demo.es>" in mids


def test_run_cap_51_api_sano_postea_la_mas_vieja(monkeypatch, tmp_path,
                                                 capsys):
    # N10 end-to-end con API sano: la más vieja se postea tal cual y sale de
    # la cola; 'cap: posteados=1 perdidas=0' y rc=0
    raws = _cap_raws(51)
    posted = []

    def ok_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", ok_post)
    monkeypatch.setattr(mr, "list_ids",
                        lambda a, f, s: [(int(i), False) for i in raws])
    monkeypatch.setattr(mr, "fetch_raw", lambda a, f, e: raws.get(str(e)))
    monkeypatch.setattr(mr, "restore_unseen", lambda a, f, e: True)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    rc = mr.main(["--account", "cuenta-fake", "--state", str(tmp_path / "st.json"),
                  "--pending", str(tmp_path / "pending.json")])
    out = capsys.readouterr().out
    assert rc == 0
    assert "cap: posteados=1 perdidas=0" in out
    assert any(p["message_id"] == "<cap-0@tienda-demo.es>" for p in posted)
    assert all("total" not in p for p in posted)   # tal cual
    entries = mr.load_pending(tmp_path / "pending.json")
    assert len(entries) == 50
    assert "<cap-0@tienda-demo.es>" not in {e["message_id"] for e in entries}


# ---- N13: el servidor confirma por mensaje; skipped → reprocess

def test_post_check_solo_confirma_created_updated_unchanged():
    res = {"results": [
        {"message_id": "<a@x.es>", "order_id": 1, "action": "created"},
        {"message_id": "<b@x.es>", "order_id": 2, "action": "skipped",
         "reason": "message_id ya procesado"},
        {"message_id": "<c@x.es>", "action": "rejected", "reason": "x"},
        {"message_id": "<d@x.es>", "action": "unchanged"}]}
    assert mr._post_check(res, "<a@x.es>")[0] is True
    ok, act, reason = mr._post_check(res, "<b@x.es>")
    assert ok is False and act == "skipped" and "ya procesado" in reason
    assert mr._post_check(res, "<c@x.es>")[1] == "rejected"
    assert mr._post_check(res, "<d@x.es>")[0] is True
    # sin resultado para el mensaje → fallo explícito (nunca 'ok' a ciegas)
    ok, _act, reason = mr._post_check({"results": []}, "<a@x.es>")
    assert ok is False and "sin resultado" in reason
    assert mr._post_check(None, "<a@x.es>")[0] is False


def test_apply_mensaje_ya_procesado_se_mantiene_informando(monkeypatch, tmp_path, capsys):
    # N13: servidor responde 'skipped' → la entrada NO se borra; motivo
    # explícito y rc≠0 (antes: 'posted' con el transporte OK y datos perdidos)
    m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")

    def fake_post(token, msgs):
        return {"results": [{"message_id": m["message_id"], "order_id": 1,
                             "action": "skipped",
                             "reason": "message_id ya procesado"}]}, None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    rc = _run_apply(tmp_path, {"message_id": m["message_id"], "total": 10.0})
    assert rc == 1
    err = capsys.readouterr().err
    assert "no aplicado" in err and "ya procesado" in err
    assert len(mr.load_pending(tmp_path / "pending.json")) == 1


def test_apply_skipped_reintenta_con_reprocess_y_sale(monkeypatch, tmp_path, capsys):
    # segunda intentona con 'reprocess': true → el servidor confirma
    # 'updated': la entrada sale de la cola y rc==0
    m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")
    posts = []

    def fake_post(token, msgs):
        posts.append(dict(msgs[0]))
        if len(posts) == 1:
            return {"results": [{"message_id": m["message_id"], "order_id": 1,
                                 "action": "skipped",
                                 "reason": "message_id ya procesado"}]}, None
        return {"results": [{"message_id": m["message_id"], "order_id": 1,
                             "action": "updated"}]}, None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    rc = _run_apply(tmp_path, {"message_id": m["message_id"], "total": 10.0})
    assert rc == 0
    assert "posted" in capsys.readouterr().out
    assert "reprocess" not in posts[0]
    assert posts[1]["reprocess"] is True
    assert posts[1]["total"] == 10.0          # la propuesta viaja con el post
    assert mr.load_pending(tmp_path / "pending.json") == []


def test_apply_rejected_no_reintenta_y_mantiene(monkeypatch, tmp_path, capsys):
    # 'rejected' no es 'ya procesado' → no se reintenta con reprocess
    m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")
    posts = []

    def fake_post(token, msgs):
        posts.append(dict(msgs[0]))
        return {"results": [{"message_id": m["message_id"], "order_id": None,
                             "action": "rejected",
                             "reason": "campo demasiado largo"}]}, None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    rc = _run_apply(tmp_path, {"message_id": m["message_id"], "total": 10.0})
    assert rc == 1
    assert len(posts) == 1 and "reprocess" not in posts[0]
    assert len(mr.load_pending(tmp_path / "pending.json")) == 1
    assert "no aplicado" in capsys.readouterr().err


def test_apply_no_confirmado_guarda_la_propuesta(monkeypatch, tmp_path):
    # N13: si el servidor no confirma, la propuesta NO se pierde: la entrada
    # se mantiene y guarda el mensaje completado para el próximo intento
    m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")

    def fake_post(token, msgs):
        return {"results": []}, None          # sin resultado → no confirmado

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    rc = _run_apply(tmp_path, {"message_id": m["message_id"], "total": 10.0})
    assert rc == 1
    entries = mr.load_pending(tmp_path / "pending.json")
    assert len(entries) == 1
    assert entries[0]["msg"]["total"] == 10.0


def test_timeout_no_confirmado_cuenta_y_mantiene(monkeypatch, tmp_path, capsys):
    # N13: entrada de +6 h cuyo post el servidor no confirma → 'no-aplicada',
    # la entrada se mantiene y rc≠0
    m = _seed_cola(tmp_path, SIN_TOTAL, "falta_importe")
    p = tmp_path / "pending.json"
    entries = mr.load_pending(p)
    entries[0]["queued_at"] = (datetime.now(timezone.utc)
                               - timedelta(hours=7)).isoformat()
    mr.save_pending(p, entries)

    def fake_post(token, msgs):
        return {"results": [{"message_id": m["message_id"], "order_id": 1,
                             "action": "skipped",
                             "reason": "message_id ya procesado"}]}, None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    rc = mr._cmd_pending_timeout(p, "token-falso")
    assert rc == 1
    out = capsys.readouterr().out
    assert "no-aplicadas=1" in out and "no aplicado" in out
    assert len(mr.load_pending(p)) == 1


def test_cap_no_confirmado_cuenta_motivo(monkeypatch):
    # N13: el tope postea la más vieja; si el servidor no la confirma,
    # cuenta como perdida CON motivo explícito (no 'posteados' a ciegas)
    entries = []
    for i in range(50):
        entries.append({"message_id": f"<m{i}@x.es>", "order_ref": f"QW{i}",
                        "queued_at": (datetime.now(timezone.utc)
                                      - timedelta(hours=1)).isoformat(),
                        "intentos": 0, "reason": "falta_importe",
                        "text": "x",
                        "msg": {"message_id": f"<m{i}@x.es>", "total": 1.0}})
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")

    def fake_post(token, msgs):
        return {"results": [{"message_id": msgs[0]["message_id"], "order_id": 1,
                             "action": "skipped",
                             "reason": "message_id ya procesado"}]}, None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    cap = {"posteados": [], "perdidas": [], "motivos": []}
    mr.enqueue_pending(entries, {"message_id": "<m50@x.es>", "order_ref": "QW50",
                                 "total": 1.0}, "falta_importe", "texto",
                       post_fn=lambda ms: mr.post_batch("token-falso", ms),
                       cap_stats=cap)
    assert cap["posteados"] == []
    assert cap["perdidas"] == ["<m0@x.es>"]
    assert cap["motivos"] and "ya procesado" in cap["motivos"][0]


# ---- N14b: --reprocess en el run normal (reparar pedidos existentes)

def test_run_sin_reprocess_no_manda_reprocess(monkeypatch, tmp_path):
    # N14b: sin el flag, los mensajes se envían tal cual — nada de reprocess
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": AMZ_OK})
    assert rc == 0 and len(posted) == 1
    assert "reprocess" not in posted[0]


def test_run_con_reprocess_manda_reprocess_true(monkeypatch, tmp_path):
    # N14b: con --reprocess cada mensaje posteo lleva reprocess:true para que
    # el ingest rellene huecos del pedido ya creado en vez de responder skipped
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": AMZ_OK},
                           extra=("--reprocess",))
    assert rc == 0 and len(posted) == 1
    assert posted[0]["reprocess"] is True
    # el resto del mensaje no se toca (idempotencia por message_id intacta)
    assert posted[0]["message_id"]


def test_reprocess_dry_run_no_escribe(monkeypatch, tmp_path):
    # N14b: --reprocess con --dry-run no postea ni escribe (dry-run manda)
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": AMZ_OK},
                           extra=("--reprocess", "--dry-run"))
    assert rc == 0 and posted == []          # no se envió nada
    assert not (tmp_path / "pending.json").exists()
    assert not (tmp_path / "st.json").exists()


# ------------------------------------------------------------------- N18 faltan_datos

def test_faltan_datos_related_confirmacion_encontrada(monkeypatch, tmp_path):
    # N18: aviso de envío sin importe → postea Y encola 'faltan_datos' con
    # 'related' = el correo de confirmación que trae el importe/artículos
    # (búsqueda de himalaya mockeada).
    def fake_related(account, folder, since_iso, order_ref, exclude_id=None,
                     limit=5):
        assert order_ref == "TM20261201987654"
        return [{"message_id": "<conf-1@temu.com>",
                 "subject": "Confirmación de pedido TM20261201987654",
                 "received_at": "2026-12-01T10:00:00+00:00",
                 "text": "Pedido TM20261201987654 confirmado.\n"
                         "Total: 45,90 EUR\nAuriculares x1 | 45,90 EUR\n"}]

    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": AVISO_ENVIO},
                           related=fake_related)
    assert rc == 0 and len(posted) == 1
    e = mr.load_pending(tmp_path / "pending.json")[0]
    assert e["reason"] == "faltan_datos"
    assert e["order_ref"] == "TM20261201987654"
    assert e["related"][0]["message_id"] == "<conf-1@temu.com>"
    assert "45,90" in e["related"][0]["text"]


def test_faltan_datos_apply_reprocess_true(monkeypatch, tmp_path):
    # N18: aplicar la propuesta de una entrada 'faltan_datos' postea con
    # reprocess:true para rellenar el pedido ya creado por el aviso.
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return _ok_res(msgs), None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, AVISO_ENVIO, "faltan_datos")
    rc = _run_apply(tmp_path, {"message_id": m["message_id"], "total": 45.9,
                               "items": [{"name": "Auriculares", "quantity": 1,
                                          "price": 45.9}]})
    assert rc == 0
    assert len(posted) == 1
    assert posted[0]["reprocess"] is True
    assert posted[0]["total"] == 45.9
    assert posted[0]["items"][0]["name"] == "Auriculares"
    assert posted[0]["store"] == "temu"       # campos del aviso se conservan
    assert mr.load_pending(tmp_path / "pending.json") == []


def test_faltan_datos_busqueda_falla_sin_related(monkeypatch, tmp_path):
    # N18: si la búsqueda del buzón revienta, la entrada se encola igual sin
    # 'related' y el run no revienta (rc=0, el aviso ya se posteó).
    def boom(*a, **k):
        raise RuntimeError("himalaya caído")

    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": AVISO_ENVIO},
                           related=boom)
    assert rc == 0 and len(posted) == 1
    e = mr.load_pending(tmp_path / "pending.json")[0]
    assert e["reason"] == "faltan_datos"
    assert "related" not in e


def test_faltan_datos_sin_duplicados(monkeypatch, tmp_path):
    # N18: dos avisos distintos (message_id distintos) del mismo pedido →
    # una sola entrada 'faltan_datos' viva (dedupe por store + order_ref).
    aviso2 = mail(
        "Entregado: tu pedido TM20261201987654", "Temu <order-noreply@temu.com>",
        "<aviso-envio-2@temu.com>", "Fri, 04 Dec 2026 09:00:00 +0100",
        body="Tu pedido TM20261201987654 ha sido entregado.\n"
             "Transportista: SEUR\nNúmero de seguimiento: SEU999999999ES\n")
    rc, posted = _fake_run(monkeypatch, tmp_path,
                           {"1": AVISO_ENVIO, "2": aviso2})
    assert rc == 0 and len(posted) == 2
    entries = mr.load_pending(tmp_path / "pending.json")
    assert len(entries) == 1
    assert entries[0]["reason"] == "faltan_datos"
    assert entries[0]["order_ref"] == "TM20261201987654"


# ------------------------------------------------------------------- N18b

def test_timeout_faltan_datos_reprocess_unchanged_sale(monkeypatch, tmp_path,
                                                       capsys):
    # N18b: entrada 'faltan_datos' de 7 h → el timeout postea con reprocess:true
    # y el servidor responde 'unchanged' → sale de la cola limpia (rc=0), no se
    # atasca en 'skipped: ya procesado' como antes.
    posted = []

    def fake_post(token, msgs):
        posted.extend(msgs)
        return {"results": [{"message_id": msgs[0]["message_id"],
                             "order_id": 1, "action": "unchanged"}]}, None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, AVISO_ENVIO, "faltan_datos")
    entries = mr.load_pending(tmp_path / "pending.json")
    entries[0]["queued_at"] = (datetime.now(timezone.utc)
                               - timedelta(hours=7)).isoformat()
    mr.save_pending(tmp_path / "pending.json", entries)
    rc = mr.main(["--pending-timeout", "--account", "c",
                  "--pending", str(tmp_path / "pending.json")])
    assert rc == 0
    assert len(posted) == 1
    assert posted[0]["reprocess"] is True
    assert posted[0]["message_id"] == m["message_id"]
    assert mr.load_pending(tmp_path / "pending.json") == []
    assert "timeout: posteados=1" in capsys.readouterr().out


def test_timeout_faltan_datos_rejected_se_mantiene_rc1(monkeypatch, tmp_path,
                                                       capsys):
    # N18b: si el post con reprocess no confirma (rejected), la entrada se
    # mantiene con su motivo y rc≠0 (nada en silencio).
    def fake_post(token, msgs):
        return {"results": [{"message_id": msgs[0]["message_id"],
                             "order_id": 1, "action": "rejected",
                             "reason": "no autorizado"}]}, None

    monkeypatch.setattr(mr, "post_batch", fake_post)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, AVISO_ENVIO, "faltan_datos")
    entries = mr.load_pending(tmp_path / "pending.json")
    entries[0]["queued_at"] = (datetime.now(timezone.utc)
                               - timedelta(hours=7)).isoformat()
    mr.save_pending(tmp_path / "pending.json", entries)
    rc = mr.main(["--pending-timeout", "--account", "c",
                  "--pending", str(tmp_path / "pending.json")])
    assert rc == 1
    assert "no-aplicadas=1" in capsys.readouterr().out
    assert [e["message_id"] for e in
            mr.load_pending(tmp_path / "pending.json")] == [m["message_id"]]


def test_cap_faltan_datos_reprocess_no_cuenta_perdida():
    # N18b: una entrada 'faltan_datos' desbordada por la cap se postea con
    # reprocess:true y, si el servidor responde 'unchanged', se cuenta como
    # 'posteados' (no 'perdidas').
    cap = {"posteados": [], "perdidas": [], "motivos": []}
    posted = []

    def post_fn(msgs):
        posted.extend(msgs)
        return {"results": [{"message_id": msgs[0]["message_id"],
                             "order_id": 1, "action": "unchanged"}]}, None

    base = time.time()
    entries = mr.enqueue_pending(
        [], {"message_id": "<fd@x.es>", "store": "x", "order_ref": "777"},
        "faltan_datos", "aviso", now=base - 1000)
    for i in range(mr.PENDING_MAX):
        entries = mr.enqueue_pending(
            entries, {"message_id": f"<m{i}@x.es>", "store": "x",
                      "order_ref": str(i)}, "falta_importe", "",
            now=base, post_fn=post_fn, cap_stats=cap)
    assert len(posted) == 1
    assert posted[0]["message_id"] == "<fd@x.es>"
    assert posted[0]["reprocess"] is True
    assert cap["posteados"] == ["<fd@x.es>"]
    assert cap["perdidas"] == []


def test_search_related_paginacion_con_tope(monkeypatch):
    # N18b: un order_ref común no provoca paginación infinita; se corta en
    # max_pages por campo y se devuelve todo lo encontrado (sin perder nada).
    calls = {"n": 0}

    def fake_run(args, **kwargs):
        calls["n"] += 1
        start = calls["n"] * 1000    # ids únicos por llamada (sin solape)
        ids = [{"id": start + i} for i in range(100)]
        return mr.subprocess.CompletedProcess(args, 0, json.dumps(ids), "")

    monkeypatch.setattr(mr.subprocess, "run", fake_run)
    found = mr._search_related_envelopes("a", "INBOX", "2026-12-01", "COMUN")
    assert calls["n"] == 20            # subject + body × 10 páginas
    assert len(found) == 2000          # todo lo encontrado se devuelve


# ------------------------------------------------------------------- N18c

def test_order_has_all_distingue_completo():
    assert mr._order_has_all({"total": 10.0, "item_count": 2}) is True
    assert mr._order_has_all({"total": 10.0, "items": [{"name": "x"}]}) is True
    assert mr._order_has_all({"total": None, "item_count": 2}) is False   # sin importe
    assert mr._order_has_all({"total": 10.0, "item_count": 0}) is False   # sin artículos
    assert mr._order_has_all({"total": 10.0}) is False                    # sin items


def test_no_encola_pedido_ya_completo(monkeypatch, tmp_path, capsys):
    # N18c: pedido ya completo → el aviso se postea igual, pero NO encola.
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": AVISO_ENVIO},
                           check=lambda *a, **k: True)
    assert rc == 0 and len(posted) == 1
    assert mr.load_pending(tmp_path / "pending.json") == []
    assert "ya-completos=1" in capsys.readouterr().out


def test_encola_pedido_incompleto(monkeypatch, tmp_path):
    # N18c: pedido incompleto → sí encola (comportamiento previo intacto).
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": AVISO_ENVIO},
                           check=lambda *a, **k: False)
    assert rc == 0 and len(posted) == 1
    assert mr.load_pending(tmp_path / "pending.json")[0]["reason"] == "faltan_datos"


def test_encola_si_consulta_falla(monkeypatch, tmp_path):
    # N18c fail-safe: la consulta devuelve None (red caída) → se encola igual.
    rc, posted = _fake_run(monkeypatch, tmp_path, {"1": AVISO_ENVIO},
                           check=lambda *a, **k: None)
    assert rc == 0 and len(posted) == 1
    assert mr.load_pending(tmp_path / "pending.json")[0]["reason"] == "faltan_datos"


def test_resuelve_entrada_pedido_completo_al_inicio(monkeypatch, tmp_path,
                                                    capsys):
    # N18c: entrada en cola de un pedido ya completo → sale al empezar el run
    # contada como 'resueltas' (sin LLM, sin postear).
    monkeypatch.setattr(mr, "post_batch", lambda t, ms: (_ok_res(ms), None))
    monkeypatch.setattr(mr, "list_ids", lambda a, f, s: [])
    monkeypatch.setattr(mr, "_fetch_order_complete", lambda *a, **k: True)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, AVISO_ENVIO, "faltan_datos")
    rc = mr.main(["--account", "c", "--state", str(tmp_path / "st.json"),
                  "--pending", str(tmp_path / "pending.json")])
    assert rc == 0
    assert mr.load_pending(tmp_path / "pending.json") == []
    assert f"resueltas=1 {m['message_id']}" in capsys.readouterr().out


def test_no_resuelve_entrada_pedido_incompleto(monkeypatch, tmp_path, capsys):
    # N18c: pedido incompleto → la entrada se queda tal cual.
    monkeypatch.setattr(mr, "post_batch", lambda t, ms: (_ok_res(ms), None))
    monkeypatch.setattr(mr, "list_ids", lambda a, f, s: [])
    monkeypatch.setattr(mr, "_fetch_order_complete", lambda *a, **k: False)
    monkeypatch.setenv("INGEST_TOKEN", "token-falso")
    m = _seed_cola(tmp_path, AVISO_ENVIO, "faltan_datos")
    rc = mr.main(["--account", "c", "--state", str(tmp_path / "st.json"),
                  "--pending", str(tmp_path / "pending.json")])
    assert rc == 0
    assert [e["message_id"] for e in
            mr.load_pending(tmp_path / "pending.json")] == [m["message_id"]]
    assert "resueltas" not in capsys.readouterr().out
