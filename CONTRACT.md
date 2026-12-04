# CONTRATO — salida de la tarea automática de correo

Lo que la rutina horaria debe enviar a buyapp, y nada más. La rutina **lee correo y parsea**;
la app **solo valida, guarda y muestra**. Este documento es el límite entre las dos: si algo
falla en el dashboard, se puede decidir de qué lado está mirando qué campo de aquí.

Versión 2 · 2026-12-04 · consume `POST /api/ingest` de buyapp.
Cambios v2: §5 (qué correo nos interesa) y §9 (correo ya procesado) definidos; secciones
posteriores renumeradas. Sin cambios en el formato de envío.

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
| `message_id` | string ≤100 | **sí** | Identidad estable del correo (cabecera `Message-ID` de IMAP, o `id` de Gmail). Reenviarlo no duplica nada. Reglas exactas en §9. |
| `store` | string ≤50 | **sí** | Minúsculas, sin espacios: `amazon`, `aliexpress`, `shein`, `temu`, `ebay`, `aliexpress_es`… El nombre visible va en la UI; aquí solo el id. |
| `order_ref` | string ≤100 | **sí** | Número de pedido tal como lo da la tienda. Sin prefijos inventados. |
| `status` | string | no | Solo uno de: `confirmed`, `preparing`, `shipped`, `out_for_delivery`, `delivered`, `cancelled`, `returned`. Si hay duda, **omitir** (ver §6). |
| `subject` | string ≤300 | no | Asunto tal cual; se muestra (junto a `sender`) en el desplegable "Correo de origen" del detalle. No interviene en validación. |
| `sender` | string ≤320 | no | Remitente del correo tal cual (`Amazon <envios@amazon.es>`). **Solo visualización**: no valida ni autoriza nada; se corta a NULL si viene vacío. Visible en el desplegable "Correo de origen" del detalle del pedido. |
| `received_at` | ISO 8601 | **sí** | Fecha del correo (no la de ejecución). Es la que manda para decidir si un estado es más nuevo (§7). Sin ella la app rechaza el mensaje: un `status` sin fecha podría retroceder un pedido. |
| `placed_at` | ISO 8601 | no | Fecha del pedido. |
| `eta_date` | `YYYY-MM-DD` | no | Entrega estimada. |
| `total` | número | no | Punto decimal, sin símbolo ni separador de miles: `59.90`. Si el correo trae `59,90`, convertir. La app rechaza los importes ambiguos (`1,234` no se sabe si son mil doscientos o uno y pico): mandarlo ya resuelto. Debe ser un número **finito**: `NaN`/`±Infinity` (literales que algunos JSON producen) no son importes y la app los descarta como ausentes — nunca se guardan ni devuelven (Security N7). Debe además ser representable en `numeric(10,2)`: máximo **±99999999.99**; por encima se descarta como ausente (QA3). |
| `currency` | string(3) | no | ISO 4217. Por defecto `EUR` si se omite. |
| `carrier` | string ≤100 | no | Transportista legible (`SEUR`, `Correos`, `MRW`, `Amazon Logistics`). |
| `tracking_number` | string ≤100 | no | |
| `tracking_url` | string ≤2048 | no | **Solo `http://` o `https://`**. Si el correo da otra cosa, omitir el campo. |
| `items` | array | no | Ver §4. |
| `reprocess` | booleano | no | `true` reaplica un mensaje **ya procesado** (mismo `message_id`) como actualización — para rellenar huecos (p.ej. los artículos) de un pedido creado antes (N13). El servidor ignora el guard de `processed_messages`, pero el resto de reglas sigue: los nulos no sobrescriben, el guard de monotonía y el piso de estados (§7). Sin `message_id`, o con un `message_id` nunca procesado → `rejected`. |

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
- `unit_price` opcional, número con punto decimal; finito como `total` (NaN/±Infinity se descartan) y con el mismo tope ±99999999.99.
- `image_url` opcional, solo http/https y ≤2048; hoy no se renderiza.
- `items` **presente y no vacío** sustituye la lista completa del pedido. Si no se manda o
  va vacío, los artículos ya guardados no se tocan.

## 5. Qué correo nos interesa (filtro)

La app no ve el buzón: **la rutina decide qué enviar**. Un correo entra solo si cumple las
tres condiciones a la vez. Si falla una, **no se envía**: nunca se manda el buzón entero ni
se envía «por si acaso».

1. **Remitente de una tienda conocida.** Se mira el **dominio** del `From` (la parte tras la
   `@`), no el nombre visible: un «Amazon» desde `gmail.com` no es Amazon. Si la cuenta de
   correo da SPF/DKIM/DMARC, se exige que pasen; si no se puede comprobar, se exige que el
   dominio esté en la lista.
2. **Contenido transaccional.** El asunto o el cuerpo habla de un pedido real: confirmación,
   preparación, envío, reparto, entrega, cancelación, devolución, o una actualización de
   seguimiento. No vale una factura suelta ni un aviso de cuenta.
3. **Pedido identificable.** Se puede extraer un `order_ref` del asunto o del cuerpo (§6,
   paso 2). Sin número de pedido no hay dónde guardarlo.

### 5.1 Tiendas y dominios aceptados

Lista inicial; se amplía con correos reales, no con suposiciones.

| `store` | dominios del remitente (sufijo) |
|---|---|
| `amazon` | `amazon.es`, `amazon.com`, `amazon.de`, `amazon.co.uk` |
| `aliexpress` | `aliexpress.com`, `aliexpress.es` |
| `shein` | `shein.com`, `shein.es`, `sheinnotice.com` (dominio real observado) |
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

- El remitente puede ser un subdominio (`envios@mail.amazon.es`): se compara por **sufijo de
  dominio**, no por igualdad exacta, pero solo con los dominios de la tabla.
- **Tienda no listada**: si el correo es claramente transaccional y trae pedido, usar como
  `store` el dominio raíz en minúsculas sin TLD (`mediamarkt`, `pccomponentes`). `unknown` se
  reserva para cuando el dominio no identifica ninguna marca (`noreply@mail123.com`). Desde
  la ronda QA 2026-12-04: una tienda no listada **además exige cabeceras
  `Authentication-Results` visibles sin `spf/dkim=fail`** (Gmail las añade en todo inbound);
  sin ellas puede ser remitente falseado y se descarta (`no_auth`). Los dominios de la tabla
  no necesitan esa comprobación.
- **Excepción de transportistas**: un aviso de empresa de transporte (GLS, ecoscooting, …)
  que trae un `order_ref` **de Amazon** identificable se procesa como `amazon` (la referencia
  fuerte lo vincula a una tienda); sin referencia de tienda, descarte normal (§5.2).
- No añadir una tienda a esta tabla solo porque llegue un correo suyo: añadirla cuando el
  usuario quiera seguir sus pedidos.

### 5.2 Qué NO nos interesa (nunca enviar)

| señal en asunto o cuerpo | motivo |
|---|---|
| «oferta», «rebajas», «% dto», «solo hoy», «chollos», «novedades» | marketing |
| «recomendado para ti», «basado en tus compras» | recomendaciones |
| «carrito abandonado», «vuelve a por», «precio ha bajado» | no es un pedido |
| «valora tu compra», «opina», «review», «cuéntanos» | opiniones |
| «contraseña», «inicia sesión», «verifica tu identidad», «nueva dirección» | cuenta/seguridad |
| «factura» de servicios (luz, teléfono, suscripciones) | no es un pedido de tienda |
| newsletter, publicidad de terceros, afiliados | publicidad |
| aviso de transporte genérico sin número de pedido de tienda | no hay `order_ref` |

Si hay duda entre transaccional y promocional, **no enviar**. Es preferible perder una
actualización a ensuciar el dashboard.

**Regla asunto-manda** (implementada tras QA 2026-12-04): los transaccionales reales llevan
pie de ofertas en el cuerpo, así que las señales de marketing **del cuerpo** solo descartan si
el asunto no es explícitamente de pedido («pedido/order/enviado/entregado/shipped/delivered»);
las señales del **asunto** (marketing, opiniones, cuenta) descartan siempre — «Valora tu
compra 402-…» con referencia válida sigue siendo una opinión y se descarta.

### 5.3 De dónde se lee

- Solo la **bandeja de entrada** o una etiqueta/carpeta dedicada (p. ej. `Compras`).
- Nunca `Spam`, `Papelera`, `Enviados` ni borradores.
- Se decide con el **texto** (asunto y cuerpo en texto plano); no se sigue ningún enlace del
  correo ni se abren adjuntos para clasificarlo.

## 6. Cómo convertir el correo en campos

1. Aplicar el filtro de §5. Si no pasa, **no enviarlo**.
2. Extraer `store` (tabla §5.1) y `order_ref`. El número de pedido aparece normalmente junto a
   «pedido», «order», «nº», «#», o en el asunto. Patrón seguro solo para Amazon
   (`\b\d{3}-\d{7}-\d{7}\b`, p. ej. `402-1234567-1234567`); para el resto, usar el número
   alfanumérico de 6–20 caracteres que acompañe a «pedido/order», validado contra el propio
   correo (la misma cadena en asunto y cuerpo). Longitudes típicas en pruebas: `7654321` (7,
   ysabelmora), `GSO9ZZ0000ZZZ01` (15, SHEIN), `Z5428000000` (11, z2u); el mínimo para un
   número **puro** es 6 dígitos y los tokens con separadores (`12-3`, `2.500`) piden 8
   caracteres — medidas y fechas no son refs. Asunto y cuerpo se parsean **por separado** y
   cada candidato se corrobora contra ambos (QA 2026-12-04: concatenarlos con `\n` hacía que
   un asunto acabado en «pedidos» se comiera la primera palabra del cuerpo y desplazara o
   perdiera refs). Los patrones se amplían con correos reales:
   **no inventar uno**. Sin `order_ref` no hay pedido: **no enviar el mensaje**; si se envía,
   la app lo rechaza igualmente.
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
5. Importes: convertir coma decimal a punto, quitar `€`/`$` y separadores de miles. Un
   separador único con 3 decimales (`21.900`, `1,234`) es ambiguo: **se omite** el campo (la
   app lo rechazaría igual; `norm_amount` replica `parse_money`).
6. Un correo con **dos pedidos distintos** genera **dos** mensajes, cada uno con su
   `order_ref` y el mismo `message_id` base más un sufijo (`<Message-ID>#1`, `<Message-ID>#2`),
   porque el `message_id` es la clave de idempotencia (§9) y no puede repetirse entre dos
   mensajes de contenido distinto. Con **tres o más** refs distintas el correo es un resumen
   o listado de cuenta, no un pedido: se **descarta entero** (`digest`) — no se mandan `#3`
   ni se elige una.

## 7. Estados: orden y fuera de secuencia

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

## 8. Respuesta y qué hacer con ella

```json
{"results": [{"message_id": "…", "order_id": 42, "action": "updated", "reason": null}]}
```

`action`: `created` | `updated` | `unchanged` | `skipped` | `rejected`.

| acción | qué hace la rutina |
|---|---|
| `created` / `updated` | nada; cuenta el mensaje como procesado |
| `unchanged` | nada; el correo no aportaba nada nuevo, pero queda registrado |
| `skipped` | ya estaba procesado (`message_id` repetido); en un envío normal el reintento funcionó, no es error. En la cola de espera (N13): la entrada **no se borra** — se reintenta una vez con `reprocess: true` (§9.2); si el servidor sigue sin confirmar, la entrada se mantiene y el script devuelve rc≠0. |
| `rejected` | **no reintentar**. Guardar `message_id` + `reason` para diagnóstico; es el aviso de que el parser o la regla de validación no encaja con ese correo. `falta received_at` o `campo demasiado largo` apuntan al parser, no a la app. |

Marcar un correo como procesado solo cuando su resultado llegue en la respuesta. Un mensaje
sin respuesta (timeout) se puede reenviar: la idempotencia lo protege.

La cola de espera (N13) aplica la misma regla: una entrada solo sale de la cola cuando la
respuesta confirma `created`, `updated` o `unchanged` para su `message_id`. Si el servidor
responde `skipped`/`rejected` o la respuesta no trae resultado para ese mensaje, la entrada
se **mantiene**, se imprime el motivo y el script devuelve rc≠0 — los datos de la propuesta
no se pierden nunca.

## 9. Correo ya procesado

### 9.1 Cómo se identifica un correo

`message_id` es la identidad del correo y la única clave de idempotencia. Reglas:

- **IMAP**: cabecera `Message-ID` **tal cual**, sin recortar, sin cambiar mayúsculas, sin
  quitar `< >`. Si supera los 100 caracteres del contrato, enviar el SHA-256 en hexadecimal
  (64 caracteres) de ese valor exacto; así sigue siendo determinista entre ejecuciones.
- **Gmail API**: el `id` interno del mensaje (estable para siempre). Si se usa IMAP sobre
  Gmail, la cabecera `Message-ID`.
- **Nunca** usar como identidad: el número de secuencia/UID del buzón, la posición en la
  bandeja, la fecha de ejecución, el asunto (se repite), ni un contador propio.
- Un correo **reenviado** por un filtro tiene un `Message-ID` nuevo: se trata como correo
  nuevo. Por eso la rutina no debe reenviarse correos a sí misma ni duplicar la bandeja.
- El `message_id` se muestra en el detalle del pedido (desplegable «Correo de origen»),
  así que **nunca debe construirse a partir de la dirección del usuario** ni
  contenerla. Si la rutina genera uno propio en vez de usar la cabecera, usa un hash estable
  del correo (SHA-256), no `usuario@dominio`.

### 9.2 Qué hace la app si se repite

- Si el `message_id` ya está en la tabla de procesados, la app responde `skipped` y devuelve
  el `order_id` del primer procesamiento, **sin modificar nada**. Esto se comprueba **antes**
  de validar el mensaje.
- **Excepción (N13)**: con el campo opcional `reprocess: true` el guard se omite y el mensaje
  se aplica como actualización — para rellenar huecos de un pedido creado antes (p.ej. los
  artículos que el correo original no traía). El resto de reglas sigue en pie: los nulos no
  sobrescriben campos existentes, el guard de monotonía y el piso de estados (§7). Sin
  `message_id`, o con un `message_id` nunca procesado → `rejected`.
- Por tanto, **reenviar no duplica pedidos ni eventos**. Es el mecanismo previsto para
  reintentos, ejecuciones solapadas y re-escaneos.

### 9.3 Qué hace la rutina con un correo que ya procesó

- **Primera vez**: enviar y esperar respuesta. Solo se da por procesado cuando la respuesta
  trae ese `message_id` con `created`, `updated`, `unchanged` o `skipped`.
- **Reintento por red/timeout/5xx/429**: reenviar el mismo lote con **los mismos**
  `message_id`. Los ya guardados volverán `skipped`; los que falten se guardan. Nunca cambiar
  el `message_id` «para que pase».
- **Respuesta parcial** (el lote se cortó a medias): reenviar solo los mensajes sin resultado,
  con su `message_id` original.
- **`rejected`**: no queda registrado en la app, así que **se puede reenviar con el mismo
  `message_id`** una vez corregido el parser o el campo que falló. No reintentar en bucle: si
  el `reason` es del propio correo (`falta order_ref`), ese correo no interesa y se descarta.
- **Corregir un correo ya aceptado**: reenviarlo con el mismo `message_id` no hace nada
  (`skipped`). Para **rellenar huecos** de un pedido creado antes (datos que faltaban),
  reenviarlo con `reprocess: true` (N13): el servidor aplica la actualización
  sin duplicar nada y siguen las reglas de §9.2. Si los datos eran
  **incorrectos** (no faltantes),
  corregirlos **a mano con el PATCH del dashboard**; no se manda el mismo correo con otro
  `message_id` para forzar el cambio, porque eso sería un correo distinto y ensuciaría el
  histórico.
- Un `message_id` **no se reutiliza jamás** para contenido distinto. Si un correo necesita
  varios mensajes (§6.6), van con sufijo `#1`, `#2`. Tres o más refs distintas hacen del
  correo un resumen: descarte `digest`, sin sufijos (§6.6).

### 9.4 Cursor de la rutina

- Guardar el punto de lectura del buzón (`UIDVALIDITY` + último `UID` por carpeta, o
  `historyId` de Gmail) para no releer el archivo entero en cada ejecución.
- Si el cursor se pierde o el buzón cambia (`UIDVALIDITY` distinto), releer solo los
  **últimos 7 días** y dejar que la app responda `skipped` a lo ya visto. Nunca reenviar el
  buzón completo.
- La rutina **no borra** filas de `processed_messages` ni toca la base de datos: si se vacía
  esa tabla, los correos antiguos se reprocesarían como nuevos. Solo la app escribe ahí.

## 10. Arranque y límites

- Primera ejecución: solo ventana de 7 días hacia atrás (o desde la última ejecución
  guardada), para no inundar el dashboard con el archivo del buzón.
- Una ejecución por hora. Si una ejecución tarda más de una hora, la siguiente debe solaparse
  sin problema: la idempotencia y la unicidad `(store, order_ref)` lo soportan.
- La rutina no borra pedidos, no cambia estados a mano y no llama a `PATCH`.

## 11. Lo que la rutina NO puede prometer

- `subject` y `sender` solo se muestran en el desplegable cerrado "Correo de origen" del
  detalle del pedido (datos escapados; nada de ellos participa en reglas).
- **Leer un correo lo marca como leído** (himalaya no tiene export de solo lectura, tampoco
  `--dry-run`): la rutina intenta restaurar UNREAD tras cada export, pero es best-effort y
  puede haber correos que queden marcados si el proceso muere a mitad.
- **Fallo de export**: un correo que no se puede descargar no se reintenta para siempre —
  en cuanto otro correo más nuevo avance el cursor, ese id queda saltado. Para recuperarlo:
  `--fresh` (relee la ventana) o bajar `--window-days`; la idempotencia por `message_id`
  hace seguro el reproceso.
- Tiendas nuevas sin `Authentication-Results` visibles se descartan (`no_auth`): la rutina no
  audita SPF/DKIM por su cuenta, confía en lo que el proveedor anota al recibir.
- **Tope de cuerpo**: el parser lee como máximo los primeros **400 KB** del texto del correo
  (cota anti-DoS, Security B1). Si el `order_ref` estuviera más allá del tope, el correo se
  descarta por `no_order_ref`; aceptado por diseño — ningún correo de pedido real llega a ese
  tamaño con datos útiles (lo que sigue es pie de newsletter).
- Si un correo trae dos pedidos distintos, enviar **dos** mensajes, uno por `order_ref` (§6.6).
- Si un correo trae un pedido cuya `store` no está en la lista conocida, usar el dominio real
  en minúsculas (`mediamarkt`, `pccomponentes`, …) en vez de `unknown`; `unknown` se reserva
  para lo que de verdad no tiene marca identificable.
