-- 0004: completa la 0002 en las bases donde se aplicó una versión intermedia.
--
-- En Supabase, la 0002 quedó aplicada el 2026-12-16 15:32 UTC desde la Mac (el LaunchAgent de
-- Nike corre con el código local y `init_schema` migra) antes de que se le sumaran
-- `listings.color_name` y el cambio de `reference_prices`. Idempotente: en una base nueva, donde la
-- 0002 ya trae todo, no cambia nada.

ALTER TABLE listings ADD COLUMN IF NOT EXISTS color_name text;

-- Referencia oficial: Nike oficial + la última captura manual de adidas por código.
-- El TTL (manual_capture_ttl_days) y la prioridad entre fuentes se aplican en código.
DROP VIEW IF EXISTS reference_prices;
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
