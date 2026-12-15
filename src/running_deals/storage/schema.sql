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
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    UNIQUE (store_id, store_product_id)
);
CREATE INDEX IF NOT EXISTS ix_listings_code ON listings(style_code);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    store_id INTEGER NOT NULL REFERENCES stores(id),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT CHECK (status IN ('ok', 'partial', 'blocked', 'error')),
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

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    size_us TEXT,
    rule TEXT NOT NULL,
    price INTEGER NOT NULL,
    reference_price INTEGER,
    reference_source TEXT,
    sent INTEGER NOT NULL DEFAULT 0
);

-- Referencia oficial (por ahora solo Nike oficial). manual_capture y ML llegan en las Fases 3 y 4.
CREATE VIEW IF NOT EXISTS reference_prices AS
SELECT l.style_code,
       MAX(p.ts) AS ts,
       MAX(p.list_price) AS reference_price,
       'nike_official' AS source,
       CAST(julianday('now') - julianday(MAX(p.ts)) AS INTEGER) AS age_days
FROM price_snapshots p
JOIN listings l ON l.id = p.listing_id
JOIN stores s ON s.id = l.store_id
WHERE s.key = 'nike' AND l.style_code IS NOT NULL
  AND p.run_id = (SELECT MAX(p2.run_id) FROM price_snapshots p2 WHERE p2.listing_id = p.listing_id)
GROUP BY l.style_code;
