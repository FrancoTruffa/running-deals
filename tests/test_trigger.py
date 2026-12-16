"""Disparador del tick: registro de ticks de la nube, avisos del heartbeat y SQL de pg_cron."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from running_deals import heartbeat
from running_deals.config import ROOT, StoresConfig, TrackedConfig, load_schedule
from running_deals.scheduler import Schedule
from running_deals.sizing import SizeNormalizer
from running_deals.storage.postgres import _LOCKDOWN
from running_deals.storage.sqlite import SqliteStorage
from running_deals.tick import run_tick
from running_deals.ticks import cloud_ticks, record_tick
from tests.conftest import TS
from tests.test_runner import _runner
from tests.test_scheduler import _cloud_transports

NOW = datetime(2026, 12, 16, 0, 5, tzinfo=UTC)  # 21:05 del 15/12 en Córdoba
SQL = ROOT / "ops/supabase/tick_trigger.sql"


def _schedule(expires: date | None = None):  # type: ignore[no-untyped-def]
    cfg = load_schedule()
    return cfg.model_copy(
        update={"ops": cfg.ops.model_copy(update={"github_token_expires": expires})}
    )


def test_record_tick_keeps_last_26_hours(storage: SqliteStorage) -> None:
    for h in (30, 25, 1):
        record_tick(storage, NOW - timedelta(hours=h))
    record_tick(storage, NOW)
    assert cloud_ticks(storage) == [NOW - timedelta(hours=25), NOW - timedelta(hours=1), NOW]


def test_only_cloud_ticks_are_recorded(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    sched = Schedule(load_schedule())
    r = _runner(tmp_path, storage, tracked, stores, sizes, _cloud_transports())
    r.runnable_stores = lambda *a, **kw: []  # type: ignore[method-assign]  # solo el registro
    asyncio.run(run_tick(r, storage, sched, where="local", now=TS))
    assert cloud_ticks(storage) == []
    asyncio.run(run_tick(r, storage, sched, where="cloud", now=TS + timedelta(minutes=15)))
    assert cloud_ticks(storage) == [TS + timedelta(minutes=15)]


def _ticks(storage: SqliteStorage, minutes: list[int]) -> None:
    for m in minutes:
        record_tick(storage, NOW - timedelta(minutes=m))


def test_heartbeat_ticks_ok(storage: SqliteStorage, stores: StoresConfig) -> None:
    _ticks(storage, list(range(15 * 95, -1, -15)))  # cada 15 min
    hb = heartbeat.build(storage, stores, _schedule(), NOW, automatic=[])
    assert "Ticks nube (24 h): 96 · mayor hueco 15 min" in hb.text
    assert "pg_cron" not in hb.text and hb.warnings == 0


def test_heartbeat_tick_gap_hint_with_expiry(storage: SqliteStorage, stores: StoresConfig) -> None:
    _ticks(storage, [300, 285, 120, 105, 0])  # hueco de 165 min
    hb = heartbeat.build(storage, stores, _schedule(date(2027, 12, 16)), NOW, automatic=[])
    assert "mayor hueco 2.8 h ⚠️ revisar pg_cron (cron.job_run_details / net._http_response)" in (
        hb.text
    )
    assert "o si venció el token de GitHub (vence el 16/12/2027)" in hb.text
    assert hb.warnings == 1


def test_heartbeat_gap_since_last_tick_counts(storage: SqliteStorage, stores: StoresConfig) -> None:
    """Un heartbeat mandado a mano (sin tick) también ve que la nube dejó de disparar."""
    _ticks(storage, [120, 105])
    hb = heartbeat.build(storage, stores, _schedule(), NOW, automatic=[])
    assert "mayor hueco 1.8 h ⚠️" in hb.text
    assert "vence el ? (ops.github_token_expires)" in hb.text


def test_heartbeat_token_expiry_warning(storage: SqliteStorage, stores: StoresConfig) -> None:
    today = date(2026, 12, 15)  # NOW en Córdoba
    for exp, text, n in (
        (today + timedelta(days=15), None, 0),
        (today + timedelta(days=14), "vence en 14 d (29/12/2026)", 1),
        (today - timedelta(days=1), "vencido el 14/12/2026", 1),
    ):
        hb = heartbeat.build(storage, stores, _schedule(exp), NOW, automatic=[])
        assert hb.warnings == n
        if text:
            assert f"⚠️ Token de GitHub del disparador {text}" in hb.text


# ---------------- SQL de pg_cron (se corre a mano en Supabase) ----------------


def test_tick_trigger_sql_is_idempotent_and_has_no_token() -> None:
    sql = SQL.read_text()
    assert "create extension if not exists pg_cron" in sql
    assert "create extension if not exists pg_net" in sql
    for job in ("rd-tick-dispatch", "rd-cron-cleanup"):
        assert f"cron.unschedule('{job}')" in sql and f"cron.schedule(\n    '{job}'" in sql
    assert "'3,18,33,48 * * * *'" in sql  # desfasado del cron de GitHub (7,22,37,52)
    assert "/actions/workflows/tick.yml/dispatches" in sql
    assert "vault.decrypted_secrets where name = 'github_tick_token'" in sql
    assert "interval '7 days'" in sql
    # nunca un token en el repo
    assert not re.search(r"github_pat_[A-Za-z0-9_]{20,}|ghp_[A-Za-z0-9]{20,}", sql)


def test_lockdown_only_touches_public_and_own_objects() -> None:
    """El lockdown de `migrate` no toca cron, net ni vault (son de Supabase, no de rd_pipeline)."""
    text = str(_LOCKDOWN.as_string(None)) if hasattr(_LOCKDOWN, "as_string") else str(_LOCKDOWN)
    assert "n.nspname = 'public'" in text
    assert "rolname = current_user" in text
