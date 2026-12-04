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
- Fechas ISO 8601 (`Z` o con offset). Valores no parseables se tratan como ausentes; un `status` fuera de los canónicos rechaza el mensaje.

## API

- `GET /health` → `{"status":"ok"}` (comprueba BD)
- `GET /api/orders?status=&store=&q=` · `GET /api/orders/{id}` (públicos, red local)
- `PATCH /api/orders/{id}` (bearer) — body: `{"status"?, "eta_date"?, "notes"?, "tracking_number"?, "tracking_url"?, "carrier"?, "note"?}` (`note` alimenta el evento manual)
- `POST /orders/{id}/status` — formulario del detalle; reutiliza la lógica del PATCH en el servidor sin exponer el token en la página.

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
