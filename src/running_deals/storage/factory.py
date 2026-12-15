"""Elige el motor de storage.

- `RD_STORAGE=postgres|sqlite` si está definido.
- Si no: Postgres si hay `SUPABASE_DB_URL`, y SQLite (`RD_DB` o data/running_deals.sqlite) si no.
"""

from __future__ import annotations

import os
from pathlib import Path

from running_deals.config import DATA_DIR
from running_deals.storage.sql import SqlStorage


def sqlite_path() -> Path:
    return Path(os.environ.get("RD_DB", DATA_DIR / "running_deals.sqlite"))


def storage_kind() -> str:
    kind = os.environ.get("RD_STORAGE") or (
        "postgres" if os.environ.get("SUPABASE_DB_URL") else "sqlite"
    )
    if kind not in ("postgres", "sqlite"):
        raise ValueError(f"RD_STORAGE inválido: {kind!r} (postgres o sqlite)")
    return kind


def describe() -> str:
    """Descripción sin secretos, para mostrar al usuario."""
    if storage_kind() == "sqlite":
        return f"SQLite en {sqlite_path()}"
    url = os.environ.get("SUPABASE_DB_URL", "")
    host = url.rsplit("@", 1)[-1].split("/", 1)[0] if "@" in url else "?"
    return f"Postgres en {host}"


def open_storage() -> SqlStorage:
    if storage_kind() == "sqlite":
        from running_deals.storage.sqlite import SqliteStorage

        return SqliteStorage(sqlite_path())
    url = os.environ.get("SUPABASE_DB_URL")
    if not url:
        raise RuntimeError("RD_STORAGE=postgres pero falta SUPABASE_DB_URL (.env o GitHub Secrets)")
    from running_deals.storage.postgres import PostgresStorage

    return PostgresStorage(url)
