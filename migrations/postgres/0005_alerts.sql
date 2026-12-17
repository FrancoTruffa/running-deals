-- 0005: alertas de ofertas (Fase 5). Una fila por modelo + talle + código + precio avisado.
-- Misma estructura en src/running_deals/storage/schema.sql (SQLite).
--
-- Antispam: una alerta abierta (closed_at NULL) con la misma clave no se repite salvo que el
-- precio baje `antispam.min_drop`. Se cierra cuando deja de cumplir las reglas (volvió a lista,
-- sin stock). Con RD_ALERTS_ENABLED distinto de 'true' se guarda igual, con sent_at NULL.

-- La tabla alerts del esquema inicial (0001: una fila por listing + regla) nunca se usó: se
-- reemplaza. Si tuviera filas, la migración frena en vez de borrarlas.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM alerts) THEN
        RAISE EXCEPTION '0005: la tabla alerts vieja tiene filas; revisar a mano';
    END IF;
END
$$;
DROP TABLE alerts;

CREATE TABLE alerts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at timestamptz NOT NULL,
    akey text NOT NULL,                   -- modelo|talle US|código
    model_name text NOT NULL,
    size_us text NOT NULL,
    style_code text NOT NULL,
    color_name text,
    rules text NOT NULL,                  -- reglas cumplidas, separadas por coma
    flags text,                           -- inflado, generación (informativos)
    sale_price integer NOT NULL,
    list_price integer NOT NULL,
    reference_price integer,
    reference_source text,
    price_since timestamptz NOT NULL,     -- desde cuándo está a este precio
    stores text NOT NULL,                 -- JSON: [{store, url, size_raw, since}]
    details text NOT NULL DEFAULT '{}',   -- JSON: mínimo 90 d, mediana, lista de otros colores...
    sent_at timestamptz,                  -- NULL: no se mandó (RD_ALERTS_ENABLED apagado)
    closed_at timestamptz
);
CREATE INDEX ix_alerts_open ON alerts(akey) WHERE closed_at IS NULL;
CREATE INDEX ix_alerts_created ON alerts(created_at);
