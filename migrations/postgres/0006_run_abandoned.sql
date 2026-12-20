-- 0006: estado `abandoned` para corridas que quedaron sin terminar (finished_at NULL).
-- Pasó con Nike del 18 al 20/12: la Mac se dormía en medio de la corrida, Supabase cortaba la
-- conexión y `finish_run` ya no podía escribir. Al arrancar una corrida, las que llevan más de
-- 1 h sin terminar se marcan `abandoned` (ver Runner.run_store).
ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_status_check;
ALTER TABLE runs ADD CONSTRAINT runs_status_check
    CHECK (status IN ('ok', 'partial', 'blocked', 'error', 'abandoned'));
