"""Scheduler y tick (sin red: transportes falsos)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

from running_deals.config import (
    EventWindow,
    ScheduleConfig,
    StoresConfig,
    TrackedConfig,
    load_schedule,
)
from running_deals.domain import RunStatus
from running_deals.http.transport import BaseTransport
from running_deals.runner import Runner
from running_deals.scheduler import Schedule
from running_deals.sizing import SizeNormalizer
from running_deals.storage.sqlite import SqliteStorage
from running_deals.tick import run_tick
from tests.conftest import TS, FakeTransport, sfcc_routes, vtex_routes
from tests.test_runner import NEWSPORT_TERMS, NIKE_TERMS, _runner

# 2026-12-15 12:00 UTC = 09:00 en Córdoba (UTC-3)
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
EVENT = EventWindow(name="Evento test", start=date(2026, 12, 15), end=date(2026, 12, 16))


def _sched(**kw: object) -> Schedule:
    base = load_schedule()
    return Schedule(base.model_copy(update=kw))


def test_config_loads() -> None:
    cfg = load_schedule()
    assert cfg.normal_interval_hours == 3
    assert cfg.event_extra_checks == [time(0, 5), time(0, 30)]
    assert cfg.heartbeat.at == time(21, 0)


def test_due_normal_interval_with_tolerance(stores: StoresConfig) -> None:
    s, news = _sched(), stores.stores["newsport"]
    assert s.due("newsport", news, None, NOW) is not None  # primera corrida
    assert s.due("newsport", news, NOW - timedelta(hours=2, minutes=40), NOW) is None
    due = s.due("newsport", news, NOW - timedelta(hours=2, minutes=51), NOW)  # tolerancia 10'
    assert due is not None and "intervalo normal 3 h" in due.reason


def test_store_min_interval_wins_outside_events(stores: StoresConfig) -> None:
    s, nike = _sched(), stores.stores["nike"]
    assert s.due("nike", nike, NOW - timedelta(hours=5), NOW) is None
    assert s.due("nike", nike, NOW - timedelta(hours=5, minutes=55), NOW) is not None


def test_event_interval_and_extra_checks(stores: StoresConfig) -> None:
    s, nike = _sched(events=[EVENT]), stores.stores["nike"]
    assert s.in_event(NOW)
    assert s.interval(nike, NOW) == timedelta(minutes=45)  # en eventos, también Nike
    assert s.due("nike", nike, NOW - timedelta(minutes=30), NOW) is None
    assert s.due("nike", nike, NOW - timedelta(minutes=36), NOW) is not None
    # 00:10 local del 16/12 = 03:10 UTC; última corrida 23:50 local -> toca el chequeo de 00:05
    midnight = datetime(2026, 12, 16, 3, 10, tzinfo=UTC)
    due = s.due("nike", nike, midnight - timedelta(minutes=20), midnight)
    assert due is not None and "00:05" in due.reason
    # el chequeo ya se hizo (00:06) -> a las 00:10 no toca de nuevo
    assert s.due("nike", nike, midnight - timedelta(minutes=4), midnight) is None


def test_event_dates_are_local() -> None:
    s = _sched(events=[EventWindow(name="x", start=date(2026, 12, 16), end=date(2026, 12, 16))])
    assert not s.in_event(datetime(2026, 12, 16, 2, 0, tzinfo=UTC))  # 23:00 del 15 en Córdoba
    assert s.in_event(datetime(2026, 12, 16, 3, 0, tzinfo=UTC))


def test_heartbeat_due_once_per_day_after_hour() -> None:
    s = _sched()
    before = datetime(2026, 12, 15, 23, 59, tzinfo=UTC)  # 20:59 local
    after = datetime(2026, 12, 16, 0, 1, tzinfo=UTC)  # 21:01 local del 15
    assert not s.heartbeat_due(before, None)
    assert s.heartbeat_due(after, None)
    assert s.heartbeat_due(after, "2026-12-14")
    assert not s.heartbeat_due(after, "2026-12-15")
    assert s.local_date(after) == "2026-12-15"


def test_schedule_validation() -> None:
    with pytest.raises(ValueError):
        EventWindow(name="x", start=date(2026, 12, 2), end=date(2026, 12, 1))
    with pytest.raises(ValueError):
        ScheduleConfig.model_validate({"normal_interval_hours": 0})


# ---------------- tick ----------------


def _cloud_transports() -> dict[str, BaseTransport]:
    return {
        "newsport": FakeTransport(vtex_routes("newsport", NEWSPORT_TERMS)),
        **{s: FakeTransport(sfcc_routes(s)) for s in ("dexter", "moov", "stockcenter")},
    }


def test_tick_runs_due_cloud_stores_then_nothing(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    sched = _sched()
    sent: list[bool] = []

    def hb(now: datetime, force: bool) -> str | None:
        sent.append(force)
        return None

    r = _runner(tmp_path, storage, tracked, stores, sizes, _cloud_transports())
    res = asyncio.run(run_tick(r, storage, sched, where="cloud", now=TS, heartbeat=hb))
    assert {x.store for x in res.results} == {"newsport", "dexter", "moov", "stockcenter"}
    assert all(x.status is RunStatus.OK for x in res.results)
    assert sent == [False] and res.did_something
    status = res.to_status("123")
    assert status["stores"]["newsport"]["status"] == "ok" and status["github_run_id"] == "123"
    assert "postgres" not in json.dumps(status)

    # 15 minutos después no hay nada vencido
    r2 = _runner(tmp_path, storage, tracked, stores, sizes, _cloud_transports())
    res2 = asyncio.run(run_tick(r2, storage, sched, where="cloud", now=TS + timedelta(minutes=15)))
    assert res2.due == [] and not res2.did_something


def test_tick_force_store_and_nike_refused_in_cloud(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    sched = _sched()
    r = _runner(tmp_path, storage, tracked, stores, sizes, _cloud_transports())
    asyncio.run(run_tick(r, storage, sched, where="cloud", now=TS))
    r = _runner(tmp_path, storage, tracked, stores, sizes, _cloud_transports())
    res = asyncio.run(run_tick(r, storage, sched, where="cloud", now=TS, force_stores=["dexter"]))
    assert [x.store for x in res.results] == ["dexter"]
    with pytest.raises(ValueError, match="no corre en cloud"):
        asyncio.run(run_tick(r, storage, sched, where="cloud", now=TS, force_stores=["nike"]))


def test_runner_uses_event_interval_for_min_interval_stores(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    now = {"t": TS}

    def make() -> Runner:
        t = FakeTransport(vtex_routes("nike", NIKE_TERMS))
        r = _runner(tmp_path, storage, tracked, stores, sizes, {"nike": t})
        r.clock = lambda: now["t"]
        r.in_event = lambda _ts: True
        r.event_interval = timedelta(minutes=45)
        return r

    assert asyncio.run(make().run_all("nike"))[0].status is RunStatus.OK
    now["t"] = TS + timedelta(minutes=30)
    res = asyncio.run(make().run_all("nike"))[0]
    assert res.status is RunStatus.SKIPPED and "45 min" in (res.error or "")
    now["t"] = TS + timedelta(minutes=46)
    assert asyncio.run(make().run_all("nike"))[0].status is RunStatus.OK
