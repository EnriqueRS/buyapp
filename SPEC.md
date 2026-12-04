# buyapp — dashboard de pedidos online en curso

Dashboard web que muestra los pedidos online en curso, alimentado por una rutina horaria
que lee el correo y hace `POST /api/ingest`. Esta app **no** lee el correo: solo almacena y
muestra.

## Infraestructura ya existente (no crear otra)

- Postgres 17 ya corriendo: contenedor `postgres`, red externa `postgres-vector_default`.
- Base `buyapp` y rol `buyapp` ya creados. Credenciales en `/docker/buyapp/.env` (modo 600):
  `POSTGRES_HOST=postgres`, `POSTGRES_PORT=5432`, `POSTGRES_DB=buyapp`, `POSTGRES_USER`,
  `POSTGRES_PASSWORD`, `INGEST_TOKEN`, `APP_PORT=8510`.
- El contenedor de la app se une a la red externa `postgres-vector_default` y llega a
  `postgres:5432`. El puerto del host es 8510 (libre).

## Modelo de datos

Estados canónicos (texto + CHECK):
`confirmed`, `preparing`, `shipped`, `out_for_delivery`, `delivered`, `cancelled`, `returned`.

### orders

| columna | tipo | notas |
|---|---|---|
| id | bigserial PK | |
| store | text NOT NULL | id de tienda en minúsculas: `amazon`, `aliexpress`, `shein`… |
| external_ref | text NOT NULL | nº de pedido en la tienda |
| status | text NOT NULL DEFAULT 'confirmed' | CHECK con los estados de arriba |
| currency | char(3) NOT NULL DEFAULT 'EUR' | |
| total | numeric(10,2) | NULL si el correo no lo trae |
| placed_at | timestamptz | fecha del pedido |
| eta_date | date | entrega estimada |
| carrier | text | transportista |
| tracking_number | text | |
| tracking_url | text | |
| title | text | resumen legible, p.ej. «2 artículos» |
| notes | text | nota manual |
| created_at / updated_at | timestamptz NOT NULL DEFAULT now() | updated_at por trigger o en el UPDATE |

`UNIQUE (store, external_ref)` — es la clave de upsert.

### order_items

`id bigserial PK`, `order_id FK → orders ON DELETE CASCADE`, `name text NOT NULL`,
`quantity int NOT NULL DEFAULT 1`, `unit_price numeric(10,2)`, `image_url text`.

### order_events (historial / trazabilidad)

`id bigserial PK`, `order_id FK ON DELETE CASCADE`, `status text NOT NULL`,
`occurred_at timestamptz NOT NULL DEFAULT now()`, `source text` (`email` | `manual`),
`note text`.

Solo se inserta un evento cuando el estado cambia (o en un override manual). Guardar
también el estado inicial al crear el pedido.

### processed_messages (idempotencia de la rutina)

`message_id text PRIMARY KEY`, `order_id bigint NULL FK ON DELETE SET NULL`,
`store text`, `subject text`, `received_at timestamptz`,
`processed_at timestamptz NOT NULL DEFAULT now()`.

Si el `message_id` ya existe, el mensaje se ignora (la rutina puede reintentar sin duplicar).

## API

Autenticación: `Authorization: Bearer $INGEST_TOKEN` en `POST /api/ingest` y `PATCH`.
`GET` público en la red local. `GET /health` → `{"status":"ok"}` (comprueba la BD).

### POST /api/ingest

```json
{"messages":[{
  "message_id":"<id IMAP o Gmail>",
  "store":"amazon",
  "order_ref":"123-4567890-1234567",
  "status":"shipped",
  "subject":"Tu pedido ha sido enviado",
  "received_at":"2026-12-04T09:12:00Z",
  "placed_at":"2026-12-01T18:00:00Z",
  "eta_date":"2026-12-06",
  "total":59.90,
  "currency":"EUR",
  "carrier":"SEUR",
  "tracking_number":"...",
  "tracking_url":"https://...",
  "items":[{"name":"Auriculares X","quantity":1,"unit_price":59.90}]
}]}
```

- Campos ausentes o `null` **no** sobrescriben lo ya guardado.
- `store` + `order_ref` obligatorios; si faltan, ese mensaje se descarta con
  `action:"rejected"` y un `reason`, sin abortar el resto del lote.
- Crea el pedido si no existe; si existe, actualiza y añade evento solo si cambió el estado.
- `items` presente y no vacío → reemplaza la lista de artículos.
- Respuesta 200: `{"results":[{"message_id","order_id","action","reason"}]}` donde
  `action` ∈ `created|updated|unchanged|skipped|rejected`.
- Lote de hasta 500 mensajes; errores por mensaje no rompen el lote.

### GET /api/orders?status=&store=&q=

Lista para el dashboard: campos de `orders` + `item_count`. `q` busca en
`external_ref`, `title`, `store` y nombres de artículos. Orden: en curso primero por
`eta_date` ascendente (sin fecha al final), luego `updated_at` descendente.

### GET /api/orders/{id}

Pedido + `items` + `events` (más reciente primero).

### PATCH /api/orders/{id}

Cuerpo: `{"status"?, "eta_date"?, "notes"?, "tracking_number"?, "tracking_url"?, "carrier"?}`.
Añade evento con `source:"manual"` si cambia el estado.

## Dashboard (UI)

- Página única `/` server-rendered (Jinja2) + `/orders/{id}` de detalle. Sin SPA ni build.
- Cabecera con contadores: pedidos en curso, entregados últimos 7 días, importe en curso.
- Filtro por estado (chips), por tienda (select) y búsqueda de texto; sin recargar si es
  fácil, si no, formulario GET.
- Cada pedido: tienda, nº de pedido, título/artículos, importe, badge de estado,
  fecha estimada (y aviso si está atrasado), enlace de seguimiento.
- Detalle: artículos con precio, timeline de eventos y formulario para cambiar el estado
  a mano (usa `PATCH`).
- Español, tema oscuro, responsive a móvil, sin dependencias JS externas ni CDN.
- Fechas en Europe/Madrid.

## Stack y entrega

- Python 3.12 + FastAPI + uvicorn + psycopg (v3) + Jinja2. Sin ORM.
- `Dockerfile` + `docker-compose.yml` (`container_name: buyapp`, `restart: unless-stopped`,
  red externa `postgres-vector_default`, `env_file: .env`, `ports: "${APP_PORT}:8510"`).
- Migración SQL en `db/schema.sql`, aplicada al arrancar de forma idempotente
  (`CREATE TABLE IF NOT EXISTS`, extensión no necesaria).
- `scripts/seed_demo.py` con 5 pedidos de ejemplo (marcados como demo) para probar la UI;
  debe poder borrarlos.
- Tests con `pytest` para: upsert/idempotencia (mismo `message_id` dos veces), evento solo
  al cambiar estado, campos nulos no sobrescriben, rechazo sin `order_ref`, y `GET /api/orders`
  ordenando correctamente.
- Nada de secretos en el código ni en la imagen.
