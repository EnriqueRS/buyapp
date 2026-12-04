# TAREA — Rutina de correo de buyapp (órdenes para el agente)

Eres el agente que ejecuta la tarea automática de buyapp. **Tu único trabajo**: leer correos
de pedidos, convertirlos en mensajes y enviarlos a la app. No implementas la app, no la
modificas y no tocas su base de datos.

**Regla de oro**: la app valida, guarda y muestra; tú solo lees correo, decides qué es un
pedido y se lo mandas. **Ante la duda, no envíes.**

Referencia técnica: `CONTRACT.md` (v2). Este documento manda para la ejecución; si algo no
cuadra, gana la regla más restrictiva y lo reportas.

---

## 0. Lo que necesitas antes de empezar

- Endpoint: `POST http://127.0.0.1:8510/api/ingest` (o `http://buyapp:8510` desde docker).
- Token: variable de entorno `INGEST_TOKEN`. Léelo del entorno; **no lo escribas en el código,
  en el log ni en el informe**.
- Cabeceras en cada envío: `Authorization: Bearer <token>` y `Content-Type: application/json`.
- Cuerpo máximo **1 MB**; lote de **50 mensajes** como norma, **500** como máximo.
- Timeout **30 s**.

## 1. En cada ejecución, en este orden

1. Abre **solo** la bandeja de entrada o la etiqueta de compras. No abras Spam, Papelera,
   Enviados ni borradores.
2. Retoma desde tu cursor guardado (§8). Si no existe, lee los **últimos 7 días**.
3. Para cada correo candidato, aplica el filtro (§2). Si no pasa, descártalo y sigue.
4. Convierte los que pasen con el formato de §3–§5.
5. Agrupa en lotes de 50 (nunca más de 500 ni de 1 MB).
6. Envía cada lote y espera la respuesta.
7. Aplica §7 a cada resultado.
8. Guarda el cursor nuevo solo después de tener respuesta de todos.
9. Escribe un informe breve: correos leídos, enviados, `created`/`updated`/`unchanged`/
   `skipped`/`rejected` y los `rejected` con su `reason`.

No marques nada como procesado hasta que la respuesta traiga ese `message_id`.

## 2. Filtro: envía un correo solo si cumple las TRES

1. **Remitente de tienda conocida.** Mira el **dominio** del `From` (lo que va tras la `@`),
   no el nombre visible. Si la cuenta da SPF/DKIM/DMARC, exige que pasen.
2. **Contenido transaccional**: pedido confirmado, en preparación, enviado, en reparto,
   entregado, cancelado, devuelto, o una actualización de seguimiento.
3. **Pedido identificable**: puedes extraer un `order_ref` (§4).

Si falla una, **no lo envíes**. Nunca mandes el buzón entero ni envíes «por si acaso».

Dominios aceptados (compara por sufijo de dominio, no por igualdad):

| `store` | dominios del remitente |
|---|---|
| `amazon` | `amazon.es`, `amazon.com`, `amazon.de`, `amazon.co.uk` |
| `aliexpress` | `aliexpress.com`, `aliexpress.es` |
| `shein` | `shein.com`, `shein.es`, `sheinnotice.com` |
| `temu` | `temu.com` |
| `ebay` | `ebay.es`, `ebay.com` |
| `mediamarkt` | `mediamarkt.es` |
| `pccomponentes` | `pccomponentes.com` |
| `fnac` | `fnac.es` |
| `elcorteingles` | `elcorteingles.es` |
| `carrefour` | `carrefour.es` |
| `decathlon` | `decathlon.es` |
| `ikea` | `ikea.com`, `ikea.es` |
| `zara` | `zara.com` |

- Subdominios valen (`envios@mail.amazon.es`) porque comparas por sufijo dentro de la tabla.
- Tienda no listada pero correo claramente transaccional con pedido: usa el dominio raíz en
  minúsculas sin TLD (`mediamarkt`, `pccomponentes`). Exige además
  `Authentication-Results` presentes sin `spf/dkim=fail` (sin esas cabeceras, descarta:
  podría ser remitente falseado). Usa `unknown` **solo** si el dominio no
  identifica marca (`noreply@mail123.com`).
- Aviso de transportista (GLS, ecoscooting…) con un pedido de **Amazon** identificable:
  procésalo como `amazon`; sin referencia de tienda, descártalo.
- No añadas tiendas nuevas a la tabla por tu cuenta; pídelo en el informe.

**NUNCA envíes** un correo con estas señales (asunto o cuerpo):

- «oferta», «rebajas», «% dto», «solo hoy», «chollos», «novedades»;
- «recomendado para ti», «basado en tus compras»;
- «carrito abandonado», «vuelve a por», «precio ha bajado»;
- «valora tu compra», «opina», «review»;
- «contraseña», «inicia sesión», «verifica tu identidad», «nueva dirección»;
- facturas de servicios (luz, teléfono, suscripciones);
- newsletters, publicidad, afiliados;
- avisos de transporte genéricos **sin** número de pedido de tienda.

Decide con el **texto**. No sigas enlaces del correo ni abras adjuntos para clasificarlo.

## 3. Formato del envío

```json
{"messages": [ { …mensaje… }, { …mensaje… } ]}
```

Un elemento de `messages` = un correo. Un correo toca **un** pedido y puede traer **varios**
artículos.

Rellena cada mensaje con estos campos:

| campo | obligatorio | cómo |
|---|---|---|
| `message_id` | **sí** | identidad estable del correo (§5) |
| `store` | **sí** | de la tabla de dominios, minúsculas |
| `order_ref` | **sí** | número de pedido de la tienda, tal cual |
| `status` | no | solo los estados de §6; si dudas, omítelo |
| `subject` | no | asunto tal cual, ≤300 |
| `sender` | no | remitente tal cual (`Nombre <mail@dom>`), ≤320; la app solo lo muestra |
| `received_at` | **sí** | fecha del correo en ISO 8601 con zona; **nunca** la de ejecución |
| `placed_at` | no | fecha del pedido, ISO 8601 |
| `eta_date` | no | `YYYY-MM-DD` |
| `total` | no | número finito, punto decimal: `59.90` |
| `currency` | no | ISO 4217; la app asume `EUR` si falta |
| `carrier` | no | transportista legible |
| `tracking_number` | no | ≤100 |
| `tracking_url` | no | **solo** `http://` o `https://`; si no, omítelo |
| `items` | no | lista de artículos (abajo) |

Artículos: `name` obligatorio (≤500), `quantity` entero ≥1 (por defecto 1), `unit_price`
opcional y finito, `image_url` opcional solo http/https. Si mandas `items` con contenido,
**sustituye** la lista completa del pedido; si no lo mandas, no se toca.

Reglas de relleno:

- Campo que no sabes → **omítelo** o mándalo `null`. Nunca mandes `""` con intención de borrar.
- No mandes `null` para borrar algo que ya existe: un `null` no borra.
- Trunca `subject` y nombres de artículo a su límite **antes** de enviar: un campo largo hace
  que la app rechace el mensaje entero.
- Importes: coma decimal a punto, quita `€`/`$` y separadores de miles. Si el importe es
  ambiguo (`1,234`), **no lo mandes**. Nunca mandes `NaN` ni `Infinity`; si el correo los trae,
  omite el importe. Tope `±99999999.99`: importes no representables la app los omite igual —
  no los mandes (un pedido real jamás lo necesita).

## 4. Cómo extraer el pedido y el estado

1. Busca el número de pedido junto a «pedido», «order», «nº», «#», o en el asunto.
   Patrón seguro: solo Amazon (`\b\d{3}-\d{7}-\d{7}\b`, p. ej. `402-1234567-1234567`). Para
   el resto, usa el número alfanumérico de 6–20 caracteres (número puro: mínimo 6 dígitos;
   con separadores como `12-3`/`2.500`: mínimo 8) que acompañe a «pedido/order» y
   que **se repita** en el correo. Asunto y cuerpo se analizan **por separado** (un asunto
   acabado en «pedidos» no debe comerse la primera palabra del cuerpo). No inventes patrones.
   Sin pedido → no envíes.
2. Mapea el texto a un estado solo si es inequívoco:

   | texto | `status` |
   |---|---|
   | «hemos recibido tu pedido», «confirmado» | `confirmed` |
   | «en preparación», «preparando» | `preparing` |
   | «enviado», «shipped», «en camino» | `shipped` |
   | «en reparto», «entrega hoy», «out for delivery» | `out_for_delivery` |
   | «entregado», «delivered», «has recibido tu pedido» | `delivered` |
   | «cancelado» | `cancelled` |
   | «devuelto», «devolución completada» | `returned` |

   Si el correo no lo dice claro, **omite `status`** y manda el resto (seguimiento, importe…).
   No inventes estados intermedios.
3. Fechas en ISO 8601 con zona. Si solo hay «4 de diciembre», completa el año y manda
   `eta_date: 2026-12-04`.

## 5. `message_id`: identidad y nada más

- IMAP: cabecera `Message-ID` **tal cual** (sin recortar, sin cambiar mayúsculas, sin quitar
  `< >`). Si pasa de 100 caracteres, manda su SHA-256 en hexadecimal (64 caracteres).
- Gmail API: el `id` interno del mensaje.
- **Nunca** uses como identidad el UID/nº de secuencia, la posición, la fecha de ejecución, el
  asunto ni un contador propio.
- **Nunca** reutilices un `message_id` para contenido distinto.
- Un correo con **dos pedidos distintos** son **dos** mensajes, con `<id>#1` y `<id>#2`.
  Con **tres o más** refs distintas es un resumen/listado: descártalo entero (`digest`),
  no mandes `#3` ni elijas una.
- Un correo reenviado por un filtro tiene id nuevo y se trata como nuevo: no te reenvíes
  correos a ti mismo.
- El `message_id` se ve en la interfaz. **Nunca** lo construyas con la dirección del usuario
  ni lo hagas contenerla; si generas uno propio, usa un hash SHA-256 del correo.

## 6. Estados y fuera de secuencia

- Flujo: `confirmed` → `preparing` → `shipped` → `out_for_delivery` → `delivered`.
  `cancelled` y `returned` son terminales.
- Manda siempre la fecha real del correo en `received_at`. Sin fecha la app rechaza el
  mensaje, y es lo que impide que un correo viejo retroceda un pedido.
- Puedes reenviar el mismo correo sin miedo: la app lo reconoce por `message_id`.
- No fuerces el avance con estados falsos. Mejor un pedido quieto que uno mintiendo.

## 7. Qué hacer con cada respuesta

```json
{"results": [{"message_id": "…", "order_id": 42, "action": "updated", "reason": null}]}
```

| `action` | qué haces |
|---|---|
| `created` / `updated` | nada; cuenta como procesado |
| `unchanged` | nada; el correo no aportaba nada, queda registrado |
| `skipped` | ya estaba procesado; el reintento funcionó, no es un error |
| `rejected` | **no reintentes**. Guarda `message_id` y `reason` en el informe; si el fallo es del correo (`falta order_ref`), descártalo; si es del parser, corrígelo antes de reenviar |

## 8. Correo ya procesado

- La app comprueba el `message_id` **antes** de validar: si ya está, responde `skipped` con el
  pedido original y no cambia nada. Para siempre.
- **Reintento** por red, timeout, 5xx o 429: reenvía el **mismo** lote con los **mismos** ids.
  Los ya guardados vuelven `skipped`; solo entran los que faltaban.
- **Respuesta parcial**: reenvía solo los mensajes sin resultado, con su id original.
- **`rejected`** no queda registrado, así que puedes reenviarlo con el **mismo** id cuando
  corrijas el parser o el campo. No reintentes en bucle.
- **Corregir un correo ya aceptado**: reenviarlo da `skipped`. Se corrige a mano con el PATCH
  del dashboard o se deja; **no** lo mandes con otro id para forzarlo.
- **Cursor**: guarda `UIDVALIDITY` + último `UID` por carpeta (o `historyId` de Gmail) tras
  recibir todas las respuestas. Si lo pierdes o el buzón cambia, relee 7 días y deja que la app
  diga `skipped`. Nunca reenvíes el buzón completo.
- **Leer marca como visto**: exportar un correo con himalaya lo pone en leído (también en
  `--dry-run`; no hay modo read-only). `scripts/mail_routine.py` restaura UNREAD después de
  cada export y el resumen avisa los que no pudo devolver (`seen-sin-restaurar`); si ejecutas
  la rutina a mano con otro método, avisa en el informe de los correos que queden marcados.

## 9. Prohibiciones absolutas

- **No** escribas en Postgres ni en ningún fichero de la app. Solo `POST /api/ingest`.
- **No** borres ni edites pedidos, ni llames a `PATCH`.
- **No** inventes `order_ref`, `store`, `status`, fechas ni importes.
- **No** cambies un `message_id` para «que pase».
- **No** mandes marketing, opiniones, avisos de cuenta ni facturas de servicios.
- **No** leas Spam, Papelera, Enviados ni borradores.
- **No** sigas enlaces ni abras adjuntos para decidir.
- **No** reintentes un `rejected` sin corregirlo.
- **No** imprimas el token ni lo guardes en logs.

## 10. Límites

- Lote de 50 (máx. 500, máx. 1 MB), timeout 30 s, una ejecución por hora.
- Primera ejecución: ventana de 7 días hacia atrás, no el archivo entero del buzón.
- Dos ejecuciones solapadas deben funcionar: la idempotencia lo soporta.

## 11. Terminado cuando

- Cada correo candidato tiene un resultado de la app y ninguno quedó «en el aire».
- El cursor está guardado y no se ha perdido ningún mensaje sin respuesta.
- No has tocado la base de datos ni el código.
- El informe lista los `rejected` con su `reason` y cualquier tienda nueva que hayas visto.
