-- 0002: captura asistida de adidas (Fase 3) y color de cada listing.
--
-- El userscript inserta directo en manual_captures vía la Data API con la publishable key
-- (rol `anon`). anon solo puede INSERT de 4 columnas; no puede leer, modificar ni borrar nada.
-- El siguiente tick (rd_pipeline, dueño de la tabla) procesa las filas pendientes.
-- Misma estructura en src/running_deals/storage/schema.sql (SQLite, sin permisos ni trigger).

-- Nombre del color tal como lo publica la tienda. Cada color tiene su propio código de artículo
-- (y su propio listing): el descuento muchas veces es solo en un color del mismo modelo.
ALTER TABLE listings ADD COLUMN color_name text;

CREATE TABLE manual_captures (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    received_at timestamptz NOT NULL DEFAULT now(),
    url text NOT NULL,
    style_code text NOT NULL,
    payload jsonb,
    script_version text NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'processing', 'processed', 'duplicate', 'rejected', 'error')),
    claimed_at timestamptz,
    processed_at timestamptz,
    run_id bigint REFERENCES runs(id),
    n_snapshots integer,
    sale_price integer,                 -- los completa el procesamiento (para dedup y `captures`)
    list_price integer,
    my_size text,                       -- mi talle: 'con stock' | 'sin stock' | 'no visible' | ...
    error text,
    raw_ref text,
    -- límites que valen aunque alguien tenga la key
    CONSTRAINT mc_url CHECK (url ~ '^https://www\.adidas\.com\.ar/[^?#]{1,200}/[A-Z]{2}[0-9]{4}\.html$'),
    CONSTRAINT mc_code CHECK (style_code ~ '^[A-Z]{2}[0-9]{4}$'
                              AND style_code = substring(url FROM '([A-Z]{2}[0-9]{4})\.html$')),
    CONSTRAINT mc_version CHECK (char_length(script_version) BETWEEN 1 AND 20),
    CONSTRAINT mc_payload_size CHECK (payload IS NULL OR octet_length(payload::text) <= 200000),
    CONSTRAINT mc_payload_object CHECK (payload IS NULL OR jsonb_typeof(payload) = 'object'),
    CONSTRAINT mc_pending_has_payload CHECK (payload IS NOT NULL OR status <> 'pending')
);
CREATE INDEX ix_mc_status ON manual_captures(status, id);
CREATE INDEX ix_mc_received ON manual_captures(received_at);

-- Tope de volumen: si la key se filtra, la base no puede crecer más que esto por hora.
-- SECURITY DEFINER (dueño rd_pipeline) para contar sin darle SELECT a anon.
CREATE FUNCTION manual_captures_rate_limit() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    IF (SELECT count(*) FROM public.manual_captures
        WHERE received_at > now() - interval '1 hour') >= 60 THEN
        RAISE EXCEPTION 'manual_captures: límite de 60 capturas por hora'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE EXECUTE ON FUNCTION manual_captures_rate_limit() FROM PUBLIC;
CREATE TRIGGER manual_captures_rate_limit BEFORE INSERT ON manual_captures
    FOR EACH ROW EXECUTE FUNCTION manual_captures_rate_limit();

-- Permisos: RLS con una sola política (INSERT de anon, solo filas pendientes) y grant por columna.
ALTER TABLE manual_captures ENABLE ROW LEVEL SECURITY;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE EXECUTE ON FUNCTION manual_captures_rate_limit() FROM anon;
        REVOKE ALL ON manual_captures FROM anon;
        GRANT INSERT (url, style_code, payload, script_version) ON manual_captures TO anon;
        CREATE POLICY anon_insert_pending ON manual_captures FOR INSERT TO anon
            WITH CHECK (status = 'pending');
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE EXECUTE ON FUNCTION manual_captures_rate_limit() FROM authenticated;
        REVOKE ALL ON manual_captures FROM authenticated;
    END IF;
END $$;

-- Referencia oficial: Nike oficial + la última captura manual de adidas por código.
-- El TTL (manual_capture_ttl_days) y la prioridad entre fuentes se aplican en código.
DROP VIEW reference_prices;
CREATE VIEW reference_prices WITH (security_invoker = true) AS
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
       extract(day FROM now() - max(o.ts))::integer AS age_days
FROM listings l
JOIN stores s ON s.id = l.store_id
JOIN cur c ON c.listing_id = l.id
JOIN lst t ON t.listing_id = l.id
JOIN seen o ON o.listing_id = l.id
WHERE l.style_code IS NOT NULL AND s.key IN ('nike', 'adidas_manual')
GROUP BY l.style_code, s.key;
