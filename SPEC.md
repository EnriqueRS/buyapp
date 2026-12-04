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

## Histórico (`/history`)

La portada `/` se queda como está: pedidos **en curso**. El histórico es la vista de archivo:
todos los pedidos, incluidos `delivered`, `cancelled` y `returned`.

- Server-rendered, misma plantilla base, entrada en la cabecera (`En curso` · `Histórico` · `Estadísticas`).
- Filtros (formulario GET, sin JS): rango de fechas sobre `placed_at` (`desde`/`hasta`, por
  defecto últimos 12 meses), tienda, estado (por defecto **todos**) y búsqueda de texto `q`
  (misma semántica que en `/api/orders`).
- Orden: `placed_at` descendente (los más recientes primero), los sin fecha al final.
- Paginación de 50 por página (`?page=N`), con total de resultados.
- Cada fila: fecha del pedido, tienda, nº de pedido, título/artículos, importe, estado,
  fecha de entrega real (último evento `delivered`) y enlace al detalle.
- El detalle `/orders/{id}` ya sirve: no se duplica la timeline.

### API

`GET /api/orders` gana tres parámetros opcionales: `from`, `to` (fechas `YYYY-MM-DD` sobre
`placed_at`, inclusivas) y `page` (con `limit`, por defecto 50 en modo paginado). Devuelve
además `total` en la respuesta cuando se pide paginación. Sin parámetros, el comportamiento
actual no cambia (compatibilidad con la rutina y con `/`).

## Estadísticas (`/stats`)

Vista de solo lectura sobre el histórico. Periodo seleccionable por rango de fechas
(`from`/`to` sobre `placed_at`; por defecto últimos 12 meses) y, opcionalmente, tienda.
Todos los importes solo suman pedidos con `total` no nulo y excluyen `cancelled` en los
totales de gasto.

KPIs (tarjetas superiores):

| KPI | definición |
|---|---|
| Pedidos | nº de pedidos en el periodo |
| Gasto total | suma de `total` |
| Ticket medio | gasto total / nº de pedidos con `total` |
| Entregados | nº con `status='delivered'` |
| Tiempo medio de entrega | media de días entre `placed_at` y el primer evento `delivered` |
| % cancelados / devueltos | sobre el total del periodo |

Desgloses (barras CSS, sin librerías JS ni CDN):

1. **Por mes** — pedidos y gasto de los últimos 12 meses (o del rango elegido).
2. **Por tienda** — pedidos, gasto y ticket medio, ordenado por gasto.
3. **Por estado** — conteo de cada estado canónico.
4. **Top 5 artículos** — por unidades (`quantity` sumada) y por gasto (`quantity × unit_price`).

### API

`GET /api/stats?from=&to=&store=` → JSON con los mismos números que la página:

```json
{"period": {"from": "2025-12-04", "to": "2026-12-04"},
 "totals": {"orders": 0, "spend": 0.0, "avg_ticket": 0.0, "delivered": 0,
            "avg_delivery_days": 0.0, "cancel_rate": 0.0, "return_rate": 0.0},
 "by_month": [{"month": "2026-01", "orders": 0, "spend": 0.0}],
 "by_store": [{"store": "amazon", "orders": 0, "spend": 0.0, "avg_ticket": 0.0}],
 "by_status": [{"status": "shipped", "count": 0}],
 "top_items": [{"name": "…", "units": 0, "spend": 0.0}]}
```

Sin datos → ceros y listas vacías, nunca 500. Los agregados se hacen en SQL (no en Python
sobre 500 filas). Añadir los índices que hagan falta (`orders(placed_at)`,
`order_events(order_id, status)` ya existe).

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
- Tests añadidos para histórico y estadísticas: filtro `from`/`to` de `/api/orders` (bordes de
  fecha inclusivos), paginación con `total`, y `/api/stats` con BD vacía (todo a cero, sin 500),
  con un pedido cancelado (fuera del gasto) y con un entregado (cuenta en tiempo medio).
- Nada de secretos en el código ni en la imagen.
