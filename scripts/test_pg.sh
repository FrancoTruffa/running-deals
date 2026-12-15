#!/usr/bin/env bash
# Postgres local en Docker para correr los tests de storage contra Postgres.
#   scripts/test_pg.sh up     -> levanta postgres:17 en 127.0.0.1:55432 y corre el bootstrap
#   scripts/test_pg.sh down   -> lo borra
# Después: RD_TEST_PG_URL=postgresql://rd_pipeline:test@127.0.0.1:55432/postgres uv run pytest
set -euo pipefail
NAME=running-deals-pg-test
PORT=55432
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

case "${1:-up}" in
  up)
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    docker run -d --name "$NAME" -e POSTGRES_PASSWORD=admin -p "127.0.0.1:$PORT:5432" postgres:17 >/dev/null
    until docker exec "$NAME" pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done
    sleep 1
    # Roles que existen en Supabase, para probar el cierre de la Data API.
    docker exec -i "$NAME" psql -q -U postgres -v ON_ERROR_STOP=1 \
      -c "CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN;"
    sed "s/CAMBIAR_ESTA_CONTRASEÑA/test/" "$ROOT/migrations/bootstrap_supabase.sql" \
      | docker exec -i "$NAME" psql -q -U postgres -v ON_ERROR_STOP=1
    echo "export RD_TEST_PG_URL=postgresql://rd_pipeline:test@127.0.0.1:$PORT/postgres"
    echo "export RD_TEST_PG_ADMIN_URL=postgresql://postgres:admin@127.0.0.1:$PORT/postgres"
    ;;
  down)
    docker rm -f "$NAME" >/dev/null
    ;;
  *)
    echo "uso: $0 up|down" >&2; exit 2 ;;
esac
