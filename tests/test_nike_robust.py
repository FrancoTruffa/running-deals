"""Robustez de las corridas (Nike 18–20/12): tope duro, corridas abandonadas y finish_run con la
conexión a la base cortada. Sin red: transporte falso."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from running_deals.config import StoresConfig, TrackedConfig
from running_deals.domain import RunStatus
from running_deals.http.transport import BaseTransport, RawResponse
from running_deals.runner import ABANDON_AFTER
from running_deals.sizing import SizeNormalizer
from running_deals.storage.sqlite import SqliteStorage
from tests.conftest import TS, FakeTransport, vtex_routes
from tests.test_runner import NIKE_TERMS, _runner


class SlowTransport(FakeTransport):
    """Se cuelga en cada request (Chrome trabado / Mac dormida)."""

    async def _raw_get(self, path: str) -> RawResponse:
        await asyncio.sleep(3600)
        raise AssertionError("no debería llegar")


def _status(st: SqliteStorage) -> list[tuple[Any, ...]]:
    return [
        (r["status"], r["error"], r["finished_at"] is not None)
        for r in st._all("SELECT status, error, finished_at FROM runs ORDER BY id")
    ]


def test_run_timeout_closes_browser_and_marks_error(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    nike = stores.stores["nike"].model_copy(update={"max_run_minutes": 0.001})  # 60 ms
    cfg = stores.model_copy(update={"stores": {**stores.stores, "nike": nike}})
    slow = SlowTransport(vtex_routes("nike", NIKE_TERMS))
    r = _runner(tmp_path, storage, tracked, cfg, sizes, {"nike": slow})
    res = asyncio.run(r.run_store("nike"))
    assert res.status == RunStatus.ERROR
    assert res.error == "timeout: la corrida pasó 0.001 min (se cerró el navegador)"
    assert slow.closed  # el `async with` cerró el navegador
    assert _status(storage) == [("error", res.error, True)]


def test_nike_config_has_hard_timeout(stores: StoresConfig) -> None:
    assert stores.stores["nike"].max_run_minutes == 10


def test_stale_unfinished_runs_are_abandoned(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    old = storage.start_run("nike", TS - ABANDON_AFTER - timedelta(minutes=1))
    recent = storage.start_run("dexter", TS - timedelta(minutes=20))  # puede estar corriendo
    transports: dict[str, BaseTransport] = {"nike": FakeTransport(vtex_routes("nike", NIKE_TERMS))}
    r = _runner(tmp_path, storage, tracked, stores, sizes, transports)
    asyncio.run(r.run_store("nike"))
    rows = {
        int(x["id"]): (x["status"], x["finished_at"] is not None)
        for x in storage._all("SELECT id, status, finished_at FROM runs")
    }
    assert rows[old] == ("abandoned", True)
    assert rows[recent] == (None, False)
    # una abandonada no cuenta como ok para el heartbeat / alertas
    assert storage.last_ok_run("nike") == TS


def test_finish_run_retries_after_lost_connection(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = storage.finish_run
    calls: list[str] = []

    def flaky(*a: Any, **kw: Any) -> None:
        calls.append("finish")
        if len(calls) == 1:
            raise RuntimeError("the connection is lost")
        real(*a, **kw)

    monkeypatch.setattr(storage, "finish_run", flaky)
    monkeypatch.setattr(storage, "ensure_connection", lambda: calls.append("reconnect") or True)
    transports: dict[str, BaseTransport] = {"nike": FakeTransport(vtex_routes("nike", NIKE_TERMS))}
    r = _runner(tmp_path, storage, tracked, stores, sizes, transports)
    res = asyncio.run(r.run_store("nike"))
    assert calls == ["finish", "reconnect", "finish"]
    assert res.status == RunStatus.ERROR and "se cortó la conexión" in (res.error or "")
    ((status, _, finished),) = _status(storage)
    assert (status, finished) == ("error", True)


def test_sqlite_v5_allows_abandoned(tmp_path: Path) -> None:
    import sqlite3

    from running_deals.storage.sqlite import SCHEMA_VERSION

    path = tmp_path / "v5.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(
        """CREATE TABLE runs (id INTEGER PRIMARY KEY, store_id INTEGER NOT NULL,
             started_at TEXT NOT NULL, finished_at TEXT,
             status TEXT CHECK (status IN ('ok', 'partial', 'blocked', 'error')),
             n_listings INTEGER NOT NULL DEFAULT 0, n_snapshots INTEGER NOT NULL DEFAULT 0,
             n_requests INTEGER NOT NULL DEFAULT 0, error TEXT, report TEXT);
           CREATE TABLE listings (id INTEGER PRIMARY KEY, store_id INTEGER NOT NULL,
             model_id INTEGER, url TEXT NOT NULL, store_product_id TEXT NOT NULL, style_code TEXT,
             title TEXT NOT NULL, brand TEXT, status TEXT NOT NULL, suggested_model TEXT,
             color_name TEXT, suggested_new_model TEXT, unmapped_reason TEXT,
             first_seen TEXT NOT NULL, last_seen TEXT NOT NULL);
           INSERT INTO runs(store_id, started_at) VALUES (1, '2026-12-18T11:50:00+00:00');
           PRAGMA user_version = 5;"""
    )
    conn.close()
    st = SqliteStorage(path)
    st.init_schema()
    assert st.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    later = datetime(2026, 12, 20, tzinfo=UTC)
    assert st.abandon_stale_runs(later, later) == [1]
    assert st.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    st.close()


def test_stuck_run_does_not_block_next_one(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    """20/12: la corrida colgada de las 17:37 contaba para min_interval_hours (6 h)."""
    storage.start_run("nike", TS - timedelta(hours=2))  # colgada, sin terminar
    transports: dict[str, BaseTransport] = {"nike": FakeTransport(vtex_routes("nike", NIKE_TERMS))}
    r = _runner(tmp_path, storage, tracked, stores, sizes, transports)
    (res,) = asyncio.run(r.run_all("nike"))
    assert res.status == RunStatus.OK
