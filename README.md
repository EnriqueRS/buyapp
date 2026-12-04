# buyapp

Dashboard de pedidos online en curso (FastAPI + Postgres, sin ORM ni JS externo).
Lo alimenta una rutina externa vía `POST /api/ingest`; esta app **no** lee el correo.

## Arranque

```bash
cd /docker/buyapp
cp .env.example .env && chmod 600 .env   # rellenar credenciales (base y rol ya creados)
docker compose up -d --build
```

El esquema (`db/schema.sql`) se aplica solo al arrancar, de forma idempotente.
En el host: `http://localhost:8510` (dashboard) y `http://localhost:8510/health`.

## Variables (en `.env`)

| variable | uso |
|---|---|
| `POSTGRES_HOST/PORT/DB/USER/PASSWORD` | conexión a la base `buyapp` del contenedor `postgres` |
| `INGEST_TOKEN` | bearer para `POST /api/ingest` y `PATCH /api/orders/{id}` |
| `MAIL_ACCOUNTS` | cuentas de himalaya para la rutina (lista separada por comas; los nombres reales no van en el repo) |
| `APP_PORT` | puerto publicado en el host (8510) |

## Ingest (curl)

```bash
set -a; . ./.env; set +a
curl -s -X POST localhost:8510/api/ingest \
  -H "Authorization: Bearer $INGEST_TOKEN" -H 'Content-Type: application/json' \
  -d '{"messages":[{
    "message_id":"mail-001","store":"amazon","order_ref":"123-4567890-1234567",
    "status":"shipped","carrier":"SEUR","total":59.90,"eta_date":"2026-12-06",
    "items":[{"name":"Auriculares X","quantity":1,"unit_price":59.90}]}]}'
```

- `action` ∈ `created|updated|unchanged|skipped|rejected`; el mismo `message_id` dos veces → `skipped`.
- Campos `null`/ausentes no sobrescriben; lote máx. 500 mensajes; un mensaje inválido se rechaza sin romper el lote.
- `received_at` es **obligatorio** (CONTRACT v1): cualquier mensaje sin él se rechaza con `falta received_at`, traiga o no `status`, sin tocar el pedido ni marcarlo como procesado.
- Fechas ISO 8601 (`Z` o con offset). Valores no parseables se tratan como ausentes; un `status` fuera de los canónicos rechaza el mensaje.
- **Importes:** se aceptan formatos europeos: `"59,90"`→59.90, `"1.234,56"` y `"1,234.56"`→1234.56. Con separador único más de 2 decimales (`"1,234"`, `"12,3456"`, `"1.234"`) es ambiguo y se descarta (campo ausente); grupos de miles mal formados, ídem. `NaN`/`±Infinity` se descartan siempre (CONTRACT §3, N7): nunca llegan a la BD ni al JSON. Lo mismo con importes no representables en `numeric(10,2)` (`|x| > 99999999.99`, QA3): campo ausente, mensaje procesado.
- **Correos fuera de orden (guard de monotonía):** si el `received_at` del mensaje es anterior al último evento del pedido, el estado se ignora, no se crea evento, no se reemplazan los artículos y los campos ya rellenados no se sobrescriben (solo se rellenan huecos). Un correo **posterior** al último evento sí puede cambiar el estado, salvo descenso desde terminales: desde `delivered`/`cancelled`/`returned` solo se acepta `returned`, ni con fecha futura. El PATCH manual nunca se bloquea.

## API

- `GET /health` → `{"status":"ok"}` (comprueba BD)
- `GET /api/orders?status=&store=&q=` · `GET /api/orders/{id}` (públicos, red local)
  - `GET /api/orders` gana `from`/`to` (`YYYY-MM-DD`, inclusivos sobre `placed_at` en
    Europe/Madrid) y `page` (con `limit`, por defecto 50/página).
    En modo paginado ordena `placed_at DESC NULLS LAST` y añade `total`, `page` y `pages` a la respuesta.
    Sin esos parámetros el comportamiento no cambia. `page` se acota a 1..10000: páginas
    más allá del total devuelven lista vacía con `total`/`pages` correctos (nunca 500).
- `GET /api/stats?from=&to=&store=` — periodo por defecto últimos 12 meses cerrados a
  hoy (tope 36 meses). Criterios: `spend` excluye `cancelled` y solo suma `total` no
  nulos; `avg_ticket = gasto / nº de pedidos no cancelados con total` (elección: el
  texto del SPEC dividiría por todos los del periodo; así el ticket es coherente con el
  gasto mostrado); `cancel_rate`/`return_rate` son fracciones 0–1; `avg_delivery_days` =
  media de días entre `placed_at` y el **primer** evento `delivered`; `top_items` es top 5
  por unidades (su `spend` excluye cancelados; las unidades cuentan todos).
  Pedidos sin `placed_at` quedan fuera de las sumas del periodo.
- `PATCH /api/orders/{id}` (bearer) — body: `{"status"?, "eta_date"?, "notes"?, "tracking_number"?, "tracking_url"?, "carrier"?, "note"?}` (`note` alimenta el evento manual)
- `POST /orders/{id}/status` — formulario del detalle; reutiliza la lógica del PATCH en el servidor sin exponer el token en la página.

## Seguridad (auditoría 2026-12-04)

- **URLs:** `tracking_url` e `image_url` solo se guardan si empiezan por `http(s)://`
  (case-insensitive); otro esquema (p. ej. `javascript:`) se ignora (no sobrescribe).
- **Anti-CSRF:** middleware rechaza 403 los métodos mutantes con
  `Sec-Fetch-Site: cross-site` o `Origin` distinto del host cuando no hay esa cabecera
  (curl/rutina sin Origin siguen funcionando).
- **Tamaño:** cuerpo máximo 1 MB (413, sin leer entero) y cotas por campo — excederse
  **rechaza** el mensaje (ingest) o da 400 (PATCH): title≤200, subject≤300, sender≤320, name≤500,
  store≤50, external_ref≤100, tracking_number≤100, URLs≤2048, notes/note≤2000.
- **Token:** comparación con `hmac.compare_digest`.
- **Contenedor:** usuario no-root (uid 1000), `cap_drop: ALL`, `no-new-privileges`,
  rootfs `read_only` + tmpfs `/tmp`, `mem_limit` y `pids_limit: 128`.
- Sin `/docs`, `/redoc` ni `/openapi.json`; los errores internos del ingest salen como
  `"error interno"` genérico y se registran en el log del contenedor.
- Consciente del SPEC: `GET` sin auth en red local (M1 de la auditoría no aplicable).

## Rutina de correo (`scripts/mail_routine.py`)

Lee INBOX con `himalaya` y envía a `POST /api/ingest`
solo lo que pasa el filtro del CONTRACT v2 (§5). Corre en el host con `python3`
(3.12+, solo stdlib); el token se lee del entorno (`INGEST_TOKEN`), nunca del
código. Las cuentas de himalaya **no se escriben en el repo**: define
`MAIL_ACCOUNTS=c1,c2` (p. ej. en `/docker/buyapp/.env`, que está en
`.gitignore`, o en el entorno del planificador).

```bash
python3 scripts/mail_routine.py --dry-run --account <cuenta> --limit 20  # sin enviar
set -a && . ./.env && set +a && python3 scripts/mail_routine.py --budget 300
```

- Flags: `--account` (repetible; sin él se usa `MAIL_ACCOUNTS`, y si no está,
  `personal,work`), `--dry-run` (imprime lo que enviaría; no avanza el
  cursor ni toca la BD), `--limit` (máx. correos leídos, por defecto 200), `--budget`
  (segundos por ejecución), `--window-days`, `--fresh` (ignora cursor), `--state`
  (por defecto `~/.local/state/buyapp/routine_state.json`), `--reprocess` (N14b:
  manda `reprocess: true` a cada mensaje para rellenar huecos de pedidos ya
  creados; úsalo con `--fresh` para reparar desde el buzón; con `--dry-run` no
  envía nada y sin él no cambia nada).
- **Cola de espera LLM**: si el parser saca tienda y referencia pero le falta el
  importe o los artículos, el correo NO se postea: entra en
  `~/.local/state/buyapp/pending.json` (modo 600, máx. 50 entradas, texto
  plano ≤20 KB) con motivo `falta_importe` / `falta_articulos`. El envío al
  LLM lo hace la rutina del Leader; el script solo expone la cola:
  - `--pending-list`: imprime las entradas en JSON.
  - `--pending-apply FICHERO`: propuesta `{message_id, total?, items?}`. Se
    valida con las mismas reglas del ingest (total finito >0 ≤99999999.99;
    items ≤20, name ≤300, quantity 1-99, price opcional; enteros JSON
    enormes como 10^400 se rechazan sin reventar). Si es coherente, postea
    el mensaje completado y saca la entrada; si no, la entrada se queda y
    suma intento. A los 3 intentos inválidos se postea tal cual (nunca se
    pierde el correo).
  - Timeout (N8): corre **automático al inicio de cada run** (nunca en
    `--dry-run`) y también a mano con `--pending-timeout`. Las entradas con
    más de 6 h se postean tal cual y salen; si una entrada lleva más de 24 h
    sin poder postearse, cuenta como `perdida` en el resumen, da rc≠0 y se
    mantiene en la cola — la cola nunca poda entradas al cargarlas, así que
    nada desaparece en silencio.
  - Tope (N10): la cola guarda máx. 50 entradas. Al llenarse, la más vieja se
    postea tal cual (mismo camino de respaldo que el timeout, sin campos
    inventados); si el post falla y hay que liberar hueco, la entrada se
    retira pero cuenta como `perdida` en el resumen (`cap: posteados=N
    perdidas=M`, solo contadores) y el run devuelve rc≠0 — ningún descarte
    silencioso.
  - Avisos de estado (N11): un aviso de envío/recogida/entrega (status de
    envío, tracking/carrier extraídos, o asunto de aviso) NO se encola aunque
    falte el importe: actualiza estado/seguimiento, no es un pedido nuevo —
    se postea tal cual. `falta_importe` solo si parece confirmación de pedido
    (sin status ni tracking); `falta_articulos` solo si hay total y no hay
    items. Al cargar la cola se reevalúa el motivo: lo que ya no cumple
    criterio se postea tal cual en ese mismo run y sale, contándose en el
    resumen (`reeval: posteados=N fallidos=M`); lo que no se extrajo sigue
    vacío, nunca se inventa.
  - Confirmación por mensaje (N13): una entrada de la cola solo sale cuando el
    servidor confirma `created`/`updated`/`unchanged` para su `message_id`
    (el transporte OK no basta: antes un `skipped` del servidor borraba la
    entrada y perdía la propuesta). Si el servidor responde `skipped`/
    `rejected` o la respuesta no trae resultado, la entrada se mantiene, se
    imprime el motivo (`no aplicado <mid>: <reason>`) y el run devuelve rc≠0;
    la propuesta se guarda en la entrada para el próximo intento.
    `--pending-apply` con `skipped` reintenta una vez con `reprocess: true`
    (CONTRACT §9.2): la relectura rellena huecos de un pedido ya creado sin
    pisotear las reglas del servidor. El tope del enqueue también anota el
    motivo de cada descarte (`cap no aplicado <mid>: <reason>`).
  - `--no-defer`: desactiva la cola y postea directamente (el timeout
    automático sigue drenando lo que ya estuviera en cola; `--dry-run` nunca
    escribe la cola).
- Cursor: último id IMAP procesado por cuenta; sin cursor, ventana de 7 días. Solo
  INBOX. Idempotencia por `message_id` (cabecera tal cual; SHA-256 si >100): reenviar
  da `skipped`.
- **Leer un correo lo marca como visto** (himalaya 1.2 no tiene export read-only, ni
  en `--dry-run`): el script guarda el estado previo por envelope y restaura UNREAD
  tras el export (`himalaya flag remove … seen`, best-effort). Si algo falla a medio
  exportar, un correo puede quedar marcado leído: se ve como `seen-sin-restaurar` en
  el resumen.
- El stderr de himalaya **nunca se imprime** (todos los subprocess capturan); se
  verificó que los errores de auth no revelan la app password del `auth.cmd`.
- Reglas duras: un mensaje por correo (dos refs válidas → sufijos `#1/#2`; tres o más
  se descarta como resumen); `order_ref` con dígitos y corroborado (junto a
  «pedido/order» o repetido en el correo), patrón fijo solo para Amazon
  (`\d{3}-\d{7}-\d{7}`); dominio no listado exige `Authentication-Results` sin fallos
  (si no, descarte `no_auth`); descartes de marketing, opiniones, cuenta, facturas y avisos
  de transporte sin tienda; `items`/`eta`/`carrier`/`tracking` best-effort: si no
  salen claros, se omiten (nunca inventar). Resumen final: leídos, candidatos,
  acciones y descartes con motivo.
- Si el export de un correo falla, ese id no avanza el cursor él solo: en cuanto otro correo
  más nuevo se procese en la misma o posterior ejecución, queda saltado hasta `--fresh`
  (o ventana mayor). Es deliberado para no reintentar en bucle; la idempotencia por
  `message_id` hace seguro reprocesar.

## Tests

Usan la **base real** de `buyapp` (el SPEC lo permite) con una tienda desechable
`pytest-<run>` y `message_id` prefijados; el fixture los borra al terminar.
Corren dentro del contenedor porque `POSTGRES_HOST=postgres` solo resuelve en la
red `postgres-vector_default`:

```bash
docker compose --profile test run --rm tests   # pytest
```

## Datos demo

```bash
docker compose exec buyapp python scripts/seed_demo.py            # 5 pedidos (refs DEMO-*)
docker compose exec -T buyapp python scripts/seed_demo.py --reset # borrarlos
```
