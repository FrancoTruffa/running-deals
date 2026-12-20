"""Storage sobre Postgres (Supabase), con migraciones SQL versionadas.

Conexión por `SUPABASE_DB_URL`: el **Session pooler** de Supabase (IPv4, puerto 5432), con el rol
propio `rd_pipeline` (usuario `rd_pipeline.<project-ref>`). Ver docs/cloud-setup.md.

Sin prepared statements (`prepare_threshold=None`), para no depender del modo del pooler.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from contextlib import AbstractContextManager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from running_deals.config import ROOT
from running_deals.storage.sql import SqlStorage

MIGRATIONS_DIR = ROOT / "migrations" / "postgres"
_MIGRATION_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")

# Tablas que la Data API de Supabase puede ver (con su propia política RLS). Todo lo demás queda
# sin privilegios para anon/authenticated. manual_captures: sus permisos exactos (anon solo
# INSERT de 4 columnas) los define la migración 0002 y el lockdown no los toca.
DATA_API_TABLES: frozenset[str] = frozenset({"manual_captures"})

_LOCKDOWN = sql.SQL("""
DO $$
DECLARE t record;
BEGIN
    FOR t IN
        SELECT c.relname, c.relkind FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)
          AND c.relkind IN ('r', 'v', 'S') AND NOT (c.relname = ANY({allowed}::text[]))
    LOOP
        IF t.relkind = 'r' THEN
            EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t.relname);
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
            EXECUTE format('REVOKE ALL ON public.%I FROM anon', t.relname);
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
            EXECUTE format('REVOKE ALL ON public.%I FROM authenticated', t.relname);
        END IF;
    END LOOP;
END $$;
""")


def _pg(sql: str) -> str:
    """El SQL común usa `?`; psycopg usa `%s` (y `%` literal se escribe `%%`)."""
    return sql.replace("%", "%%").replace("?", "%s")


def migration_files(directory: Path = MIGRATIONS_DIR) -> list[tuple[str, Path]]:
    found = []
    for path in sorted(directory.glob("*.sql")):
        m = _MIGRATION_RE.match(path.name)
        if m is None:
            raise ValueError(f"nombre de migración inválido: {path.name} (esperado 0001_algo.sql)")
        found.append((m.group(1), path))
    versions = [v for v, _ in found]
    if len(set(versions)) != len(versions):
        raise ValueError(f"versiones de migración repetidas: {versions}")
    return found


class PendingMigrationsError(RuntimeError):
    """La base y el código no coinciden en migraciones; solo el tick de GitHub migra."""


class PostgresStorage(SqlStorage):
    _LOCK_CLAUSE = " FOR UPDATE SKIP LOCKED"

    def __init__(self, url: str, *, connect_timeout: int = 15) -> None:
        self._url = url
        self._connect_timeout = connect_timeout
        self.conn = self._connect()

    def _connect(self) -> psycopg.Connection[Any]:
        # keepalives + tcp_user_timeout: una conexión muerta (Mac dormida, pooler que la cerró)
        # falla en segundos en vez de colgar la corrida.
        conn = psycopg.connect(
            self._url,
            autocommit=True,
            row_factory=dict_row,
            prepare_threshold=None,
            connect_timeout=self._connect_timeout,
            application_name="running-deals",
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=3,
            tcp_user_timeout=60_000,
        )
        conn.execute("SET TIME ZONE 'UTC'")
        return conn

    def ensure_connection(self) -> bool:
        if not (self.conn.closed or self.conn.broken):
            try:
                self.conn.execute("SELECT 1")
                return False
            except psycopg.OperationalError:
                pass
        with suppress(psycopg.Error):
            self.conn.close()
        self.conn = self._connect()
        return True

    def close(self) -> None:
        self.conn.close()

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        return self.conn.execute(_pg(sql), tuple(params))

    def _executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        with self.conn.cursor() as cur:
            cur.executemany(_pg(sql), rows)

    def _tx(self) -> AbstractContextManager[Any]:
        return self.conn.transaction()

    def _ts(self, ts: datetime) -> datetime:
        if ts.tzinfo is None:
            raise ValueError("timestamp sin zona horaria: todo se guarda en UTC")
        return ts.astimezone(UTC)

    def _json(self, obj: Any) -> Jsonb:
        return Jsonb(obj)

    def db_size_bytes(self) -> int:
        row = self.conn.execute("SELECT pg_database_size(current_database()) AS n").fetchone()
        return int(row["n"]) if row else 0

    # ---------- migraciones ----------

    def check_role(self) -> None:
        """El pipeline no corre como superusuario ni como `postgres` (usa rd_pipeline)."""
        row = self.conn.execute(
            """SELECT current_user AS who, rolsuper, rolbypassrls FROM pg_roles
               WHERE rolname = current_user"""
        ).fetchone()
        assert row is not None
        r: dict[str, Any] = row
        if r["who"] == "postgres" or r["rolsuper"] or r["rolbypassrls"]:
            raise RuntimeError(
                f"conectado como {r['who']!r} (superusuario o bypassrls). El pipeline usa el rol "
                "rd_pipeline: ver migrations/bootstrap_supabase.sql y docs/cloud-setup.md"
            )

    def migrate(self, directory: Path = MIGRATIONS_DIR) -> list[str]:
        """Aplica las migraciones pendientes, cada una en su transacción. Devuelve las aplicadas."""
        self.check_role()
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                   version text PRIMARY KEY,
                   name text NOT NULL,
                   applied_at timestamptz NOT NULL DEFAULT now())"""
        )
        done = {
            r["version"]
            for r in self.conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        applied = []
        for version, path in migration_files(directory):
            if version in done:
                continue
            with self.conn.transaction():
                self.conn.execute(path.read_text(encoding="utf-8").encode())
                self.conn.execute(
                    "INSERT INTO schema_migrations(version, name) VALUES (%s, %s)",
                    (version, path.name),
                )
            applied.append(path.name)
        self.lockdown()
        return applied

    def lockdown(self) -> None:
        """Data API cerrada: RLS en todas las tablas propias y nada para anon/authenticated,
        salvo las de DATA_API_TABLES. Se repite en cada `migrate` (es idempotente)."""
        with self.conn.transaction():
            self.conn.execute(_LOCKDOWN.format(allowed=sql.Literal(sorted(DATA_API_TABLES))))

    def migration_state(self, directory: Path = MIGRATIONS_DIR) -> tuple[list[str], list[str]]:
        """(pendientes, desconocidas): archivos sin aplicar y versiones de la base que este
        código no tiene (checkout viejo)."""
        exists = self.conn.execute("SELECT to_regclass('public.schema_migrations') AS t").fetchone()
        done: set[str] = set()
        if exists and exists["t"] is not None:
            done = {
                r["version"] for r in self.conn.execute("SELECT version FROM schema_migrations")
            }
        files = migration_files(directory)
        pending = [p.name for v, p in files if v not in done]
        unknown = sorted(done - {v for v, _ in files})
        return pending, unknown

    def init_schema(self) -> None:
        """Las corridas que no son el tick de GitHub (LaunchAgent, map-code, add-model, run-once
        local) **nunca migran**: solo verifican que la base esté al día y, si no, frenan."""
        self.check_role()
        pending, unknown = self.migration_state()
        if pending:
            raise PendingMigrationsError(
                f"la base tiene migraciones pendientes ({', '.join(pending)}). Las aplica solo el "
                "tick de GitHub después del push a main (`gh workflow run tick.yml` para no "
                "esperar). Las corridas locales nunca migran."
            )
        if unknown:
            raise PendingMigrationsError(
                f"la base tiene migraciones que este código no conoce ({', '.join(unknown)}): "
                "actualizá el checkout (git pull) antes de correr."
            )
