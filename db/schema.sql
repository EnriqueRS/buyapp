-- buyapp: esquema idempotente (aplicado al arrancar la app)
-- Sin secretos. Todo CREATE ... IF NOT EXISTS; triggers vía DROP IF EXISTS + CREATE.

CREATE TABLE IF NOT EXISTS orders (
    id              bigserial PRIMARY KEY,
    store           text NOT NULL,
    external_ref    text NOT NULL,
    status          text NOT NULL DEFAULT 'confirmed'
                    CONSTRAINT orders_status_check
                    CHECK (status IN ('confirmed','preparing','shipped',
                                      'out_for_delivery','delivered','cancelled','returned')),
    currency        char(3) NOT NULL DEFAULT 'EUR',
    total           numeric(10,2),
    placed_at       timestamptz,
    eta_date        date,
    carrier         text,
    tracking_number text,
    tracking_url    text,
    title           text,
    notes           text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT orders_store_ref_unique UNIQUE (store, external_ref)
);

CREATE TABLE IF NOT EXISTS order_items (
    id         bigserial PRIMARY KEY,
    order_id   bigint NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    name       text NOT NULL,
    quantity   int NOT NULL DEFAULT 1,
    unit_price numeric(10,2),
    image_url  text
);

CREATE TABLE IF NOT EXISTS order_events (
    id          bigserial PRIMARY KEY,
    order_id    bigint NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    status      text NOT NULL
                CONSTRAINT order_events_status_check
                CHECK (status IN ('confirmed','preparing','shipped',
                                  'out_for_delivery','delivered','cancelled','returned')),
    occurred_at timestamptz NOT NULL DEFAULT now(),
    source      text,
    note        text
);

CREATE TABLE IF NOT EXISTS processed_messages (
    message_id   text PRIMARY KEY,
    order_id     bigint REFERENCES orders(id) ON DELETE SET NULL,
    store        text,
    subject      text,
    sender       text,           -- remitente tal cual (solo visualización)
    received_at  timestamptz,
    processed_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE processed_messages ADD COLUMN IF NOT EXISTS sender text;

-- Índices para filtros del dashboard y orden
CREATE INDEX IF NOT EXISTS orders_status_idx    ON orders (status);
CREATE INDEX IF NOT EXISTS orders_store_idx     ON orders (store);
CREATE INDEX IF NOT EXISTS orders_updated_idx   ON orders (updated_at DESC);
CREATE INDEX IF NOT EXISTS orders_placed_idx    ON orders (placed_at DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS order_items_order_idx  ON order_items (order_id);
CREATE INDEX IF NOT EXISTS order_events_order_idx ON order_events (order_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS order_events_status_idx ON order_events (order_id, status);

-- updated_at automático en cualquier UPDATE
CREATE OR REPLACE FUNCTION buyapp_touch_updated_at() RETURNS trigger AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS orders_touch_updated_at ON orders;
CREATE TRIGGER orders_touch_updated_at
    BEFORE UPDATE ON orders
    FOR EACH ROW EXECUTE FUNCTION buyapp_touch_updated_at();
