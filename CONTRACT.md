# CONTRATO — salida de la tarea automática de correo

Lo que la rutina horaria debe enviar a buyapp, y nada más. La rutina **lee correo y parsea**;
la app **solo valida, guarda y muestra**. Este documento es el límite entre las dos: si algo
falla en el dashboard, se puede decidir de qué lado está mirando qué campo de aquí.

Versión 1 · 2026-12-04 · consume `POST /api/ingest` de buyapp.

## 1. Transporte

- `POST http://127.0.0.1:8510/api/ingest` (o `http://buyapp:8510` desde la red docker).
- Cabeceras: `Authorization: Bearer <INGEST_TOKEN>` y `Content-Type: application/json`.
- El token se lee de entorno (`INGEST_TOKEN`), nunca del código ni del log.
- Cuerpo máximo **1 MB**. Un mensaje típico ocupa <2 KB: enviar lotes de **50 mensajes**
  (máximo aceptado 500) y nunca acumular más de 1 MB.
- Timeout 30 s. Reintentos: solo ante error de red, 5xx o 429. **Nunca** reintentar un 400
  (lote mal formado) sin corregirlo, y **nunca** un mensaje que volvió `rejected`.
- La rutina no escribe en Postgres directamente. Solo esta API.

## 2. Estructura del envío

```json
{"messages": [ { …mensaje… }, { …mensaje… } ]}
```

Un elemento de `messages` = un correo. Un correo puede tocar **un** pedido (no varios) y
aportar **uno o varios** artículos.

## 3. Campos de cada mensaje

| campo | tipo | obligatorio | regla |
|---|---|---|---|
| `message_id` | string ≤100 | **sí** | Identidad estable del correo (cabecera `Message-ID` de IMAP, o `id` de Gmail). Reenviarlo no duplica nada. |
| `store` | string ≤50 | **sí** | Minúsculas, sin espacios: `amazon`, `aliexpress`, `shein`, `temu`, `ebay`, `aliexpress_es`… El nombre visible va en la UI; aquí solo el id. |
| `order_ref` | string ≤100 | **sí** | Número de pedido tal como lo da la tienda. Sin prefijos inventados. |
| `status` | string | no | Solo uno de: `confirmed`, `preparing`, `shipped`, `out_for_delivery`, `delivered`, `cancelled`, `returned`. Si hay duda, **omitir** (ver §5). |
| `subject` | string ≤300 | no | Asunto tal cual; solo para depurar/rechazos. No se muestra en la UI. |
| `received_at` | ISO 8601 | **sí** | Fecha del correo (no la de ejecución). Es la que manda para decidir si un estado es más nuevo (§6). Sin ella la app rechaza el mensaje: un `status` sin fecha podría retroceder un pedido. |
| `placed_at` | ISO 8601 | no | Fecha del pedido. |
| `eta_date` | `YYYY-MM-DD` | no | Entrega estimada. |
| `total` | número | no | Punto decimal, sin símbolo ni separador de miles: `59.90`. Si el correo trae `59,90`, convertir. La app rechaza los importes ambiguos (`1,234` no se sabe si son mil doscientos o uno y pico): mandarlo ya resuelto. Debe ser un número **finito**: `NaN`/`±Infinity` (literales que algunos JSON producen) no son importes y la app los descarta como ausentes — nunca se guardan ni devuelven (Security N7). |
| `currency` | string(3) | no | ISO 4217. Por defecto `EUR` si se omite. |
| `carrier` | string ≤100 | no | Transportista legible (`SEUR`, `Correos`, `MRW`, `Amazon Logistics`). |
| `tracking_number` | string ≤100 | no | |
| `tracking_url` | string ≤2048 | no | **Solo `http://` o `https://`**. Si el correo da otra cosa, omitir el campo. |
| `items` | array | no | Ver §4. |

Reglas generales: campo desconocido o `null` = «no lo sé», **no borra** lo que ya hay.
Cadena vacía = igual que `null`. Campo que supera el máximo → la app rechaza el mensaje
entero (`rejected` con `reason`); por eso la rutina debe truncar `title`/nombres antes de enviar.

## 4. Artículos (`items`)

```json
"items": [{"name": "Auriculares X", "quantity": 1, "unit_price": 59.90,
           "image_url": "https://…"}]
```

- `name` obligatorio dentro del artículo, ≤500.
- `quantity` entero ≥1, por defecto 1.
- `unit_price` opcional, número con punto decimal; finito como `total` (NaN/±Infinity se descartan).
- `image_url` opcional, solo http/https y ≤2048; hoy no se renderiza.
- `items` **presente y no vacío** sustituye la lista completa del pedido. Si no se manda o
  va vacío, los artículos ya guardados no se tocan.

## 5. Cómo convertir el correo en campos

1. Clasificar el correo: ¿es un pedido/actualización de alguna tienda conocida? Si no,
   **no enviarlo** (no mandes el buzón entero).
2. Extraer `store` y `order_ref` del cuerpo o del asunto. Sin `order_ref` no hay pedido:
   **no enviar el mensaje**; si se envía, la app lo rechaza igualmente.
3. Mapear el texto a un estado canónico. Si el correo no dice nada claro sobre el estado,
   omitir `status` y enviar solo lo demás (por ejemplo, un correo de "pedido confirmado, aquí
   tienes el seguimiento" sí aporta `tracking_number` y `tracking_url` aunque el estado ya
   estuviera puesto). Referencia de mapeo (orientativo, ampliar con casos reales):

   | texto del correo | `status` |
   |---|---|
   | "hemos recibido tu pedido", "confirmado" | `confirmed` |
   | "en preparación", "preparando" | `preparing` |
   | "enviado", "shipped", "en camino" | `shipped` |
   | "en reparto", "entrega hoy", "out for delivery" | `out_for_delivery` |
   | "entregado", "delivered", "has recibido tu pedido" | `delivered` |
   | "cancelado" | `cancelled` |
   | "devuelto", "devolución completada" | `returned` |

   Un correo promocional o de recomendaciones no es un cambio de estado.
4. Fechas siempre en ISO 8601 con zona (`2026-12-04T09:12:00Z`). Si el correo solo trae
   "4 de diciembre", completar el año y enviar solo la fecha (`eta_date: 2026-12-04`).
5. Importes: convertir coma decimal a punto, quitar `€`/`$` y separadores de miles.

## 6. Estados: orden y fuera de secuencia

Orden del flujo: `confirmed` → `preparing` → `shipped` → `out_for_delivery` → `delivered`.
`cancelled` y `returned` son terminales.

- La app no retrocede un pedido por un correo más antiguo que el último evento conocido
  (comparando `received_at`). `received_at` es obligatorio: sin él la app rechaza el mensaje,
  porque no puede saber si el estado es nuevo o viejo.
- Desde `delivered`, `cancelled` o `returned` solo se acepta avanzar a un estado posterior
  (`returned`); el resto de estados no bajan aunque el correo tenga fecha futura.
- Es correcto y esperado reenviar el mismo correo varias veces si la rutina repite una
  ejecución: la idempotencia es por `message_id`.
- Nunca inventar un estado intermedio para "forzar" el avance. Peor un pedido quieto que
  uno mintiendo.

## 7. Respuesta y qué hacer con ella

```json
{"results": [{"message_id": "…", "order_id": 42, "action": "updated", "reason": null}]}
```

`action`: `created` | `updated` | `unchanged` | `skipped` | `rejected`.

| acción | qué hace la rutina |
|---|---|
| `created` / `updated` | nada; cuenta el mensaje como procesado |
| `unchanged` | nada; el correo no aportaba nada nuevo |
| `skipped` | ya estaba procesado (`message_id` repetido); reintento correcto |
| `rejected` | **no reintentar**. Guardar `message_id` + `reason` para diagnóstico; es el aviso de que el parser o la regla de validación no encaja con ese correo. `falta received_at` o `campo demasiado largo` apuntan al parser, no a la app. |

Marcar un correo como procesado solo cuando su resultado llegue en la respuesta. Un mensaje
sin respuesta (timeout) se puede reenviar: la idempotencia lo protege.

## 8. Arranque y límites

- Primera ejecución: solo ventana de 7 días hacia atrás (o desde la última ejecución
  guardada), para no inundar el dashboard con el archivo del buzón.
- Una ejecución por hora. Si una ejecución tarda más de una hora, la siguiente debe solaparse
  sin problema: la idempotencia y la unicidad `(store, order_ref)` lo soportan.
- La rutina no borra pedidos, no cambia estados a mano y no llama a `PATCH`.

## 9. Lo que la rutina NO puede prometer

- `subject` no se muestra en ningún sitio (solo se guarda en `processed_messages` para depurar).
- Si un correo trae dos pedidos distintos, enviar **dos** mensajes, uno por `order_ref`.
- Si un correo trae un pedido cuya `store` no está en la lista conocida, usar el dominio real
  en minúsculas (`mediamarkt`, `pccomponentes`, …) en vez de `unknown`; `unknown` se reserva
  para lo que de verdad no tiene marca identificable.
