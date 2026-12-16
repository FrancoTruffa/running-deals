-- 0003: variantes detectadas y códigos desvinculados por género.
-- Misma estructura en src/running_deals/storage/schema.sql (SQLite).

-- Variante de un modelo trackeado que quedó afuera por exclude_terms (ej. "adidas Adizero Evo SL
-- Woven"). No se crea el modelo: se lista en el heartbeat y se suma a mano con `add-model`.
ALTER TABLE listings ADD COLUMN suggested_new_model text;
-- Por qué un código de tracked.yaml no está vinculado (ej. 'género mujer').
ALTER TABLE listings ADD COLUMN unmapped_reason text;

-- Red de seguridad: si la página propia de adidas de un código mapeado dice "mujer", el código se
-- desvincula del modelo en todas las tiendas (no participa en alertas) hasta que se borre la fila.
CREATE TABLE unlinked_codes (
    style_code text PRIMARY KEY,
    model_name text NOT NULL,
    reason text NOT NULL,
    created_at timestamptz NOT NULL
);
