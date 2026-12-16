"""Storage sobre SQLite (stdlib), para tests y uso local. Schema con PRAGMA user_version."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

from running_deals.storage.sql import SqlStorage

SCHEMA_VERSION = 3  # v2: observations, kv y snapshots solo con cambios; v3: manual_captures


def _iso(ts: datetime) -> str:
    if ts.tzinfo is None:
        raise ValueError("timestamp sin zona horaria: todo se guarda en UTC")
    return ts.astimezone(UTC).isoformat(timespec="seconds")


class SqliteStorage(SqlStorage):
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")

    def close(self) -> None:
        self.conn.close()

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, tuple(params))

    def _executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        self.conn.executemany(sql, rows)

    def _tx(self) -> AbstractContextManager[Any]:
        return self.conn

    def _ts(self, ts: datetime) -> str:
        return _iso(ts)

    def _json(self, obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)

    def init_schema(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"la base tiene schema v{version}, este código conoce v{SCHEMA_VERSION}"
            )
        sql = files("running_deals.storage").joinpath("schema.sql").read_text(encoding="utf-8")
        with self.conn:
            if version > 0:  # base existente: columnas agregadas a tablas que ya estaban
                cols = {r[1] for r in self.conn.execute("PRAGMA table_info(listings)")}
                if "color_name" not in cols:
                    self.conn.execute("ALTER TABLE listings ADD COLUMN color_name TEXT")
            self.conn.executescript(sql)
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def db_size_bytes(self) -> int:
        pages = self.conn.execute("PRAGMA page_count").fetchone()[0]
        size = self.conn.execute("PRAGMA page_size").fetchone()[0]
        return int(pages) * int(size)
