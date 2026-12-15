-- Bootstrap de running-deals en Supabase: se corre UNA sola vez, como `postgres`,
-- desde el SQL editor del proyecto (ver docs/cloud-setup.md).
--
-- Crea el rol `rd_pipeline`, que es con el que se conecta el pipeline (GitHub Actions y la Mac).
-- No es superusuario ni puede saltear RLS. Es dueño de las tablas que crea `running-deals migrate`,
-- y eso le alcanza para las migraciones futuras.
--
-- Antes de correrlo: reemplazá CAMBIAR_ESTA_CONTRASEÑA por una contraseña larga y aleatoria
-- (por ejemplo, la salida de `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`).
-- Esa contraseña NO se commitea: va solo en SUPABASE_DB_URL (.env y GitHub Secrets).

CREATE ROLE rd_pipeline WITH LOGIN PASSWORD 'CAMBIAR_ESTA_CONTRASEÑA'
    NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION;

GRANT USAGE, CREATE ON SCHEMA public TO rd_pipeline;
