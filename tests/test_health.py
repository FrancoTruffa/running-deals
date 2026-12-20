"""Condiciones de problema (issues con label alerta) y el caso del heartbeat del 19/12."""

from __future__ import annotations

from datetime import date, timedelta

from running_deals import health, heartbeat
from running_deals.config import StoresConfig, load_schedule
from running_deals.domain import RunStatus
from running_deals.storage.sqlite import SqliteStorage
from running_deals.ticks import record_tick
from tests.test_heartbeat import NOW, _run

AUTO = ["newsport", "nike", "dexter", "moov", "stockcenter"]


def _sched(expires: date | None = None):  # type: ignore[no-untyped-def]
    cfg = load_schedule()
    return cfg.model_copy(
        update={"ops": cfg.ops.model_copy(update={"github_token_expires": expires})}
    )


def _ticks_ok(st: SqliteStorage) -> None:
    for m in range(0, 200, 15):
        record_tick(st, NOW - timedelta(minutes=m))


def _kinds(st: SqliteStorage, stores: StoresConfig, expires: date | None = None) -> set[str]:
    return {p.kind for p in health.detect(st, stores, _sched(expires), NOW, automatic=AUTO)}


def _cloud_ok(st: SqliteStorage) -> None:
    for s in ("newsport", "dexter", "moov", "stockcenter"):
        _run(st, s, RunStatus.OK, 1)


def test_nike_unfinished_runs_and_last_ok_47h(storage: SqliteStorage, stores: StoresConfig) -> None:
    """Heartbeat del 19/12: "nike: 1 sin terminar — última ok hace 47 h" sin advertencia."""
    _ticks_ok(storage)
    _cloud_ok(storage)
    _run(storage, "nike", RunStatus.OK, 47)
    storage.start_run("nike", NOW - timedelta(hours=3))  # sin terminar
    problems = health.detect(storage, stores, _sched(), NOW, automatic=AUTO)
    assert [p.kind for p in problems] == ["stale:nike"]
    assert problems[0].title == "[alerta] Nike Argentina sin correr"
    assert "(1 sin terminar)" in problems[0].body
    hb = heartbeat.build(storage, stores, _sched(), NOW, automatic=AUTO)
    assert "nike (local): 1 sin terminar — última ok hace 47 h ⚠️ sin corrida ok en 24 h" in (
        hb.text
    )
    assert hb.warnings >= 1


def test_nike_ok_recently_is_fine(storage: SqliteStorage, stores: StoresConfig) -> None:
    _ticks_ok(storage)
    _cloud_ok(storage)
    _run(storage, "nike", RunStatus.OK, 5)
    assert _kinds(storage, stores) == set()


def test_nike_never_ran(storage: SqliteStorage, stores: StoresConfig) -> None:
    _ticks_ok(storage)
    _cloud_ok(storage)
    assert _kinds(storage, stores) == {"stale:nike"}


def test_store_failing_three_in_a_row(storage: SqliteStorage, stores: StoresConfig) -> None:
    _ticks_ok(storage)
    _cloud_ok(storage)
    _run(storage, "nike", RunStatus.OK, 1)
    for h in (3, 2):
        _run(storage, "dexter", RunStatus.BLOCKED, h)
    assert "failing:dexter" not in _kinds(storage, stores)  # 2 malas + 1 ok (la de hace 1 h)
    _run(storage, "dexter", RunStatus.ERROR, 0.5)
    _run(storage, "dexter", RunStatus.BLOCKED, 0.2)
    assert "failing:dexter" not in _kinds(storage, stores)  # la tercera más nueva es la ok
    _run(storage, "dexter", RunStatus.ERROR, 0.1)
    assert "failing:dexter" in _kinds(storage, stores)


def test_tick_gap_token_and_db(storage: SqliteStorage, stores: StoresConfig) -> None:
    _cloud_ok(storage)
    _run(storage, "nike", RunStatus.OK, 1)
    for m in (170, 155, 60, 45, 30, 15, 0):  # hueco de 95 min
        record_tick(storage, NOW - timedelta(minutes=m))
    kinds = _kinds(storage, stores, expires=NOW.date() + timedelta(days=10))
    assert kinds == {"tick_gap", "token"}
    storage.kv_set("cloud_ticks", "[]", NOW)
    _ticks_ok(storage)
    assert _kinds(storage, stores, expires=NOW.date() + timedelta(days=30)) == set()
