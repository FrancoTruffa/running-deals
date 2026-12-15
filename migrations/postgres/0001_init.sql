-- 0001: schema inicial en Postgres (Supabase). Misma estructura que
-- src/running_deals/storage/schema.sql (SQLite), con tipos nativos.
-- Corre como rd_pipeline (ver migrations/bootstrap_supabase.sql), que queda dueño de todo.
-- Precios en centavos (integer). Timestamps timestamptz en UTC.

CREATE TABLE models (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL UNIQUE,
    brand text NOT NULL,
    style_codes text NOT NULL,          -- JSON
    successor_of text
);

CREATE TABLE stores (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    key text NOT NULL UNIQUE,
    name text NOT NULL,
    platform text NOT NULL,
    base_url text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('official_brand', 'reseller', 'marketplace_official_store'))
);

CREATE TABLE listings (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    store_id bigint NOT NULL REFERENCES stores(id),
    model_id bigint REFERENCES models(id),
    url text NOT NULL,
    store_product_id text NOT NULL,
    style_code text,
    title text NOT NULL,
    brand text,
    status text NOT NULL CHECK (status IN ('mapped', 'unmapped')),
    suggested_model text,
    first_seen timestamptz NOT NULL,
    last_seen timestamptz NOT NULL,
    UNIQUE (store_id, store_product_id)
);
CREATE INDEX ix_listings_code ON listings(style_code);

CREATE TABLE runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    store_id bigint NOT NULL REFERENCES stores(id),
    started_at timestamptz NOT NULL,
    finished_at timestamptz,
    status text CHECK (status IN ('ok', 'partial', 'blocked', 'error')),
    n_listings integer NOT NULL DEFAULT 0,
    n_snapshots integer NOT NULL DEFAULT 0,
    n_requests integer NOT NULL DEFAULT 0,
    error text,
    report jsonb
);
CREATE INDEX ix_runs_store_started ON runs(store_id, started_at);

CREATE TABLE price_snapshots (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts timestamptz NOT NULL,
    run_id bigint REFERENCES runs(id),
    listing_id bigint NOT NULL REFERENCES listings(id),
    size_raw text NOT NULL,
    size_system text NOT NULL CHECK (size_system IN ('AR', 'US', 'UK', 'EU', 'CM')),
    size_us text,
    list_price integer NOT NULL,
    sale_price integer NOT NULL,
    currency text NOT NULL,
    in_stock boolean NOT NULL,
    stock_qty integer,
    seller_id text,
    promo_tags jsonb NOT NULL DEFAULT '{}',
    source text NOT NULL DEFAULT 'collector',
    raw_ref text
);
CREATE INDEX ix_snap_listing_size ON price_snapshots(listing_id, size_raw, id);
CREATE INDEX ix_snap_size ON price_snapshots(size_us);
CREATE INDEX ix_snap_ts ON price_snapshots(ts);

CREATE TABLE observations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES runs(id),
    listing_id bigint NOT NULL REFERENCES listings(id),
    ts timestamptz NOT NULL,
    n_sizes integer NOT NULL
);
CREATE INDEX ix_obs_listing_ts ON observations(listing_id, ts);

CREATE TABLE kv (
    key text PRIMARY KEY,
    value text NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE TABLE bank_promos (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    store text NOT NULL,
    bank text NOT NULL,
    weekday integer,
    discount_pct real NOT NULL,
    cap_cents integer,
    installments integer,
    valid_from text,
    valid_to text
);

CREATE TABLE alerts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts timestamptz NOT NULL,
    listing_id bigint NOT NULL REFERENCES listings(id),
    size_us text,
    rule text NOT NULL,
    price integer NOT NULL,
    reference_price integer,
    reference_source text,
    sent boolean NOT NULL DEFAULT false
);

-- price_snapshots es solo de inserción.
CREATE FUNCTION snapshots_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'price_snapshots es append-only';
END;
$$;
CREATE TRIGGER snapshots_no_update BEFORE UPDATE OR DELETE ON price_snapshots
    FOR EACH ROW EXECUTE FUNCTION snapshots_append_only();
CREATE TRIGGER snapshots_no_truncate BEFORE TRUNCATE ON price_snapshots
    FOR EACH STATEMENT EXECUTE FUNCTION snapshots_append_only();

-- Referencia oficial (por ahora solo Nike oficial). manual_capture y ML llegan en las Fases 3 y 4.
CREATE VIEW reference_prices WITH (security_invoker = true) AS
SELECT l.style_code,
       max(p.ts) AS ts,
       max(p.list_price) AS reference_price,
       'nike_official' AS source,
       extract(day FROM now() - max(p.ts))::integer AS age_days
FROM price_snapshots p
JOIN listings l ON l.id = p.listing_id
JOIN stores s ON s.id = l.store_id
WHERE s.key = 'nike' AND l.style_code IS NOT NULL
  AND p.run_id = (SELECT max(p2.run_id) FROM price_snapshots p2 WHERE p2.listing_id = p.listing_id)
GROUP BY l.style_code;
