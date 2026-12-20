-- Schema SQLite (tests y uso local). Postgres: migrations/postgres/*.sql, misma estructura.
-- Precios en centavos (INTEGER). Timestamps ISO-8601 en UTC.

CREATE TABLE IF NOT EXISTS models (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    brand TEXT NOT NULL,
    style_codes TEXT NOT NULL,          -- JSON
    successor_of TEXT
);

CREATE TABLE IF NOT EXISTS stores (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,           -- 'newsport', 'nike', 'adidas_manual'
    name TEXT NOT NULL,
    platform TEXT NOT NULL,
    base_url TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('official_brand', 'reseller', 'marketplace_official_store'))
);

CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY,
    store_id INTEGER NOT NULL REFERENCES stores(id),
    model_id INTEGER REFERENCES models(id),
    url TEXT NOT NULL,
    store_product_id TEXT NOT NULL,
    style_code TEXT,
    title TEXT NOT NULL,
    brand TEXT,
    status TEXT NOT NULL CHECK (status IN ('mapped', 'unmapped')),
    suggested_model TEXT,
    color_name TEXT,                     -- color publicado por la tienda (cada color = un código)
    suggested_new_model TEXT,            -- variante excluida de un modelo (no existe en tracked)
    unmapped_reason TEXT,                -- ej. 'género mujer' (código desvinculado)
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    UNIQUE (store_id, store_product_id)
);
CREATE INDEX IF NOT EXISTS ix_listings_code ON listings(style_code);

-- Códigos de tracked.yaml que no se vinculan a su modelo (red de seguridad: la página propia de
-- adidas dice que es de mujer). Vale para todas las tiendas hasta que se borre la fila.
CREATE TABLE IF NOT EXISTS unlinked_codes (
    style_code TEXT PRIMARY KEY,
    model_name TEXT NOT NULL,            -- modelo de tracked.yaml del que se desvinculó
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    store_id INTEGER NOT NULL REFERENCES stores(id),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT CHECK (status IN ('ok', 'partial', 'blocked', 'error', 'abandoned')),
    n_listings INTEGER NOT NULL DEFAULT 0,
    n_snapshots INTEGER NOT NULL DEFAULT 0,
    n_requests INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    report TEXT                          -- JSON: unmapped, conflictos de seller, notas
);

CREATE TABLE IF NOT EXISTS price_snapshots (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    run_id INTEGER REFERENCES runs(id),
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    size_raw TEXT NOT NULL,
    size_system TEXT NOT NULL CHECK (size_system IN ('AR', 'US', 'UK', 'EU', 'CM')),
    size_us TEXT,                        -- '10.5'; NULL si no hay certeza
    list_price INTEGER NOT NULL,
    sale_price INTEGER NOT NULL,
    currency TEXT NOT NULL,
    in_stock INTEGER NOT NULL,
    stock_qty INTEGER,
    seller_id TEXT,
    promo_tags TEXT NOT NULL DEFAULT '{}', -- JSON
    source TEXT NOT NULL DEFAULT 'collector', -- 'collector' | 'manual_capture'
    raw_ref TEXT
);
CREATE INDEX IF NOT EXISTS ix_snap_listing_ts ON price_snapshots(listing_id, ts);
CREATE INDEX IF NOT EXISTS ix_snap_size ON price_snapshots(size_us);

-- Una fila por listing mirado en cada corrida: el precio siguió vigente aunque no haya
-- snapshot nuevo (los snapshots se insertan solo cuando algo cambia).
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    ts TEXT NOT NULL,
    n_sizes INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_obs_listing_ts ON observations(listing_id, ts);

-- Estado chico del sistema (p. ej. último heartbeat enviado).
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- price_snapshots es solo de inserción.
CREATE TRIGGER IF NOT EXISTS snapshots_no_update BEFORE UPDATE ON price_snapshots
BEGIN SELECT RAISE(ABORT, 'price_snapshots es append-only'); END;
CREATE TRIGGER IF NOT EXISTS snapshots_no_delete BEFORE DELETE ON price_snapshots
BEGIN SELECT RAISE(ABORT, 'price_snapshots es append-only'); END;

CREATE TABLE IF NOT EXISTS bank_promos (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    bank TEXT NOT NULL,
    weekday INTEGER,                     -- 0=lunes; NULL = todos
    discount_pct REAL NOT NULL,
    cap_cents INTEGER,
    installments INTEGER,
    valid_from TEXT,
    valid_to TEXT
);

-- Captura asistida de adidas (Fase 3). En Postgres la llena el userscript vía la Data API
-- (anon solo INSERT); acá existe para la paridad de esquema y para procesar en tests/local.
CREATE TABLE IF NOT EXISTS manual_captures (
    id INTEGER PRIMARY KEY,
    received_at TEXT NOT NULL,
    url TEXT NOT NULL,
    style_code TEXT NOT NULL,
    payload TEXT,                        -- JSON; NULL una vez procesada (el crudo va a bronze)
    script_version TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'processing', 'processed', 'duplicate', 'rejected', 'error')),
    claimed_at TEXT,
    processed_at TEXT,
    run_id INTEGER REFERENCES runs(id),
    n_snapshots INTEGER,
    sale_price INTEGER,
    list_price INTEGER,
    my_size TEXT,
    error TEXT,
    raw_ref TEXT,
    CHECK (payload IS NOT NULL OR status <> 'pending')
);
CREATE INDEX IF NOT EXISTS ix_mc_status ON manual_captures(status, id);
CREATE INDEX IF NOT EXISTS ix_mc_received ON manual_captures(received_at);

-- Referencia oficial: Nike oficial + la última captura manual de adidas por código.
-- El TTL y la prioridad entre fuentes se aplican en código.
DROP VIEW IF EXISTS reference_prices;
CREATE VIEW reference_prices AS
WITH cur AS (  -- último snapshot de cada talle
    SELECT p.listing_id, p.list_price FROM price_snapshots p
    WHERE p.id = (SELECT max(p2.id) FROM price_snapshots p2
                  WHERE p2.listing_id = p.listing_id AND p2.size_raw = p.size_raw)
), lst AS (  -- último snapshot del listing: la lista vigente de un color de adidas (igual en
             -- todos sus talles). Un `*` que vino de la página de otro color puede quedar viejo.
    SELECT p.listing_id, p.list_price FROM price_snapshots p
    WHERE p.id = (SELECT max(p2.id) FROM price_snapshots p2 WHERE p2.listing_id = p.listing_id)
), seen AS (  -- última vez que se miró (los snapshots solo se insertan con cambios)
    SELECT listing_id, max(ts) AS ts FROM observations GROUP BY listing_id
)
SELECT l.style_code,
       max(o.ts) AS ts,
       CASE s.key WHEN 'nike' THEN max(c.list_price) ELSE max(t.list_price) END AS reference_price,
       CASE s.key WHEN 'nike' THEN 'nike_official' ELSE 'manual_capture' END AS source,
       CAST(julianday('now') - julianday(max(o.ts)) AS INTEGER) AS age_days
FROM listings l
JOIN stores s ON s.id = l.store_id
JOIN cur c ON c.listing_id = l.id
JOIN lst t ON t.listing_id = l.id
JOIN seen o ON o.listing_id = l.id
WHERE l.style_code IS NOT NULL AND s.key IN ('nike', 'adidas_manual')
GROUP BY l.style_code, s.key;

-- Alertas de ofertas (Fase 5): ver migrations/postgres/0005_alerts.sql (reemplazó a la tabla
-- alerts del esquema inicial, que nunca se usó).
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    akey TEXT NOT NULL,
    model_name TEXT NOT NULL,
    size_us TEXT NOT NULL,
    style_code TEXT NOT NULL,
    color_name TEXT,
    rules TEXT NOT NULL,
    flags TEXT,
    sale_price INTEGER NOT NULL,
    list_price INTEGER NOT NULL,
    reference_price INTEGER,
    reference_source TEXT,
    price_since TEXT NOT NULL,
    stores TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '{}',
    sent_at TEXT,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_alerts_open ON alerts(akey) WHERE closed_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_alerts_created ON alerts(created_at);
