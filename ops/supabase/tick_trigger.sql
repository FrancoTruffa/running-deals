-- Disparador del tick: pg_cron de Supabase llama a workflow_dispatch de tick.yml cada 15 min.
--
-- Por qué: el cron de GitHub Actions es "best effort" y en este repo dejó de dispararse
-- (2026-12-16: un solo evento `schedule` en ~10 h). El cron de tick.yml queda de respaldo; el
-- tick es idempotente y `concurrency: pipeline` encola los disparos que coincidan.
--
-- NO es una migración: las migraciones corren como rd_pipeline, que no tiene (ni debe tener)
-- acceso a Vault ni a cron. Se corre a mano en Supabase → SQL Editor (rol postgres). Idempotente:
-- volver a correrlo reemplaza los jobs. Ver docs/cloud-setup.md §6.
--
-- El token NUNCA va en este archivo ni en el repo. Antes de correrlo, cargalo una vez en Vault
-- pegándolo vos en el SQL Editor (fine-grained, solo este repo, "Actions: Read and write"):
--     select vault.create_secret('<token>', 'github_tick_token', 'workflow_dispatch de tick.yml');
-- Rotación (antes de que venza; actualizá también ops.github_token_expires en schedule.yaml):
--     select vault.update_secret(
--       (select id from vault.secrets where name = 'github_tick_token'), '<token nuevo>');

create extension if not exists pg_cron;
create extension if not exists pg_net;

-- 1) Disparo cada 15 min, desfasado del cron de GitHub (7,22,37,52) para no coincidir.
select cron.unschedule('rd-tick-dispatch')
where exists (select 1 from cron.job where jobname = 'rd-tick-dispatch');
select cron.schedule(
    'rd-tick-dispatch',
    '3,18,33,48 * * * *',
    $job$
    select net.http_post(
        url := 'https://api.github.com/repos/FrancoTruffa/running-deals/actions/workflows/tick.yml/dispatches',
        body := '{"ref": "main"}'::jsonb,
        headers := jsonb_build_object(
            'Authorization', 'Bearer ' || (
                select decrypted_secret from vault.decrypted_secrets where name = 'github_tick_token'
            ),
            'Accept', 'application/vnd.github+json',
            'X-GitHub-Api-Version', '2022-11-28',
            'User-Agent', 'running-deals-tick'
        ),
        timeout_milliseconds := 10000
    );
    $job$
);

-- 2) Limpieza diaria del historial de pg_cron (06:10 UTC): filas de más de 7 días.
select cron.unschedule('rd-cron-cleanup')
where exists (select 1 from cron.job where jobname = 'rd-cron-cleanup');
select cron.schedule(
    'rd-cron-cleanup',
    '10 6 * * *',
    $job$ delete from cron.job_run_details where end_time < now() - interval '7 days' $job$
);

-- Diagnóstico (copiar y correr por separado):
--   select jobname, schedule, active from cron.job where jobname like 'rd-%';
--   select j.jobname, d.status, d.return_message, d.start_time
--     from cron.job_run_details d join cron.job j using (jobid)
--     where j.jobname like 'rd-%' order by d.start_time desc limit 10;
--   -- respuestas de GitHub (pg_net las guarda unas horas): 204 = disparado; 401 = token vencido
--   -- o inválido; 403/404 = permisos del token o nombre del workflow
--   select id, status_code, left(content, 200) as content, created
--     from net._http_response order by created desc limit 10;
