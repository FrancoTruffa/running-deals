"""Capturas en el tick, en el heartbeat y `data-api-check` (MockTransport: sin red)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from running_deals import heartbeat
from running_deals.capture import data_api
from running_deals.capture.process import CaptureBatch, process_pending
from running_deals.config import StoresConfig, TrackedConfig, load_schedule
from running_deals.scheduler import Schedule
from running_deals.sizing import SizeNormalizer
from running_deals.storage.raw import RawStore
from running_deals.storage.sqlite import SqliteStorage
from running_deals.tick import run_tick
from tests.test_capture import payload

NOW = datetime(2026, 12, 16, 0, 5, tzinfo=UTC)


class _NoStores:
    """Runner mínimo: ninguna tienda vencida (solo importa el procesamiento de capturas)."""

    def __init__(self, stores: StoresConfig, tmp: Path) -> None:
        self.stores = stores
        self.raw = RawStore(tmp / "raw", ref_prefix="file:")

    def runnable_stores(self, only: str | None = None, *, where: str = "local") -> list[str]:
        return []


def _tick(runner: Any, st: SqliteStorage, where: str, hook: Any) -> Any:
    return asyncio.run(
        run_tick(runner, st, Schedule(load_schedule()), where=where, now=NOW, captures=hook)  # type: ignore[arg-type]
    )


def test_tick_processes_captures_only_in_cloud(
    storage: SqliteStorage, stores: StoresConfig, tmp_path: Path
) -> None:
    calls: list[datetime] = []

    def hook(now: datetime) -> CaptureBatch:
        calls.append(now)
        b = CaptureBatch(run_id=7)
        b.counts["processed"] += 2
        return b

    runner = _NoStores(stores, tmp_path)
    local = _tick(runner, storage, "local", hook)
    assert calls == [] and local.captures is None and not local.did_something
    cloud = _tick(runner, storage, "cloud", hook)
    assert calls == [NOW] and cloud.did_something and not cloud.failed
    assert cloud.to_status()["captures"] == {"total": 2, "processed": 2}


def test_tick_capture_failure_is_reported_not_fatal(
    storage: SqliteStorage, stores: StoresConfig, tmp_path: Path
) -> None:
    def hook(now: datetime) -> CaptureBatch:
        raise RuntimeError("supabase caído")

    res = _tick(_NoStores(stores, tmp_path), storage, "cloud", hook)
    assert res.captures_error == "RuntimeError: supabase caído" and res.failed


def test_tick_nothing_pending_does_nothing(
    storage: SqliteStorage, stores: StoresConfig, tmp_path: Path
) -> None:
    res = _tick(_NoStores(stores, tmp_path), storage, "cloud", lambda now: CaptureBatch())
    assert not res.did_something and not res.failed


# ---------------- heartbeat ----------------


def _process(
    st: SqliteStorage,
    tmp: Path,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
    at: datetime,
) -> None:
    raw = RawStore(tmp / "raw", ref_prefix="file:")
    process_pending(st, raw, tracked=tracked, stores=stores, sizes=sizes, now=at)


def test_heartbeat_capture_lines(
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
    tmp_path: Path,
) -> None:
    old = NOW - timedelta(days=9)
    storage.insert_capture(payload()["url"], "JP6623", payload(), "0.1.0", old)
    _process(storage, tmp_path, tracked, stores, sizes, old)
    storage.insert_capture(
        payload()["url"], "JP6623", payload(), "smoke-test", NOW - timedelta(hours=3)
    )
    _process(storage, tmp_path, tracked, stores, sizes, NOW - timedelta(hours=3))
    # una pendiente vieja: el cron no la procesó
    storage.insert_capture(payload()["url"], "JP6623", payload(), "0.1.0", NOW - timedelta(hours=2))
    hb = heartbeat.build(storage, stores, load_schedule(), NOW, automatic=[], tracked=tracked)
    text = hb.text
    assert "adidas (captura manual): 1 rejected ⚠️ pendientes hace 2 h (¿cron parado?)" in text
    assert "Adios Pro 4 9 d ⚠️ vencida" in text
    assert "Evo SL nunca" in text
    assert hb.warnings == 2


# ---------------- data-api-check ----------------

URL = "https://abcdefghijklmnopqrst.supabase.co"
KEY = "sb_publishable_SECRETITO123"


class FakeSupabase:
    """Responde como PostgREST con los permisos correctos (o con `leaky` permisos de más)."""

    def __init__(self, leaky: set[str] | None = None) -> None:
        self.leaky = leaky or set()
        self.requests: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        path = req.url.path.removeprefix("/rest/v1/")
        key = f"{req.method} {path}"
        if key in self.leaky:
            return httpx.Response(200 if req.method == "GET" else 204, json=[])
        profile = req.headers.get("accept-profile") or req.headers.get("content-profile")
        if profile and profile != "public":  # vault, cron y net no están expuestos
            return httpx.Response(406, json={"code": "PGRST106"})
        if req.method == "POST" and path == "manual_captures":
            body = json.loads(req.content)
            if "status" in body:
                return httpx.Response(401, json={"code": "42501", "message": "permission denied"})
            if "evil" in body["url"]:
                return httpx.Response(400, json={"code": "23514", "message": "check"})
            return httpx.Response(201)
        if path.startswith("rpc/"):
            return httpx.Response(404, json={"code": "PGRST202"})
        return httpx.Response(401, json={"code": "42501", "message": "permission denied"})


def test_data_api_check_all_ok() -> None:
    fake = FakeSupabase()
    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        checks = data_api.run_checks(client, URL, KEY)
    assert all(c.ok for c in checks), [c for c in checks if not c.ok]
    for r in fake.requests:
        assert r.headers["apikey"] == KEY and "authorization" not in r.headers
        assert "id=eq.-1" in str(r.url) or r.method in ("GET", "POST")  # nunca toca filas reales
    assert all(KEY not in repr(c) for c in checks)


def test_data_api_check_probes_tick_trigger_schemas() -> None:
    """El token de GitHub del disparador vive en Vault: anon no llega a vault, cron ni net."""
    fake = FakeSupabase()
    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        checks = {c.name: c for c in data_api.run_checks(client, URL, KEY)}
    for name in ("SELECT vault.decrypted_secrets", "SELECT cron.job", "RPC net.http_post"):
        assert checks[name].ok and checks[name].status == 406
    profiles = {
        r.headers.get("accept-profile") or r.headers.get("content-profile") for r in fake.requests
    }
    assert {"vault", "cron", "net"} <= profiles
    fake = FakeSupabase(leaky={"GET decrypted_secrets"})
    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        (bad,) = [c for c in data_api.run_checks(client, URL, KEY) if not c.ok]
    assert bad.name == "SELECT vault.decrypted_secrets"


def test_data_api_check_detects_leak() -> None:
    fake = FakeSupabase(leaky={"GET manual_captures"})
    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        checks = data_api.run_checks(client, URL, KEY)
    (bad,) = [c for c in checks if not c.ok]
    assert bad.name == "SELECT manual_captures"


@pytest.mark.parametrize(
    ("url", "key", "match"),
    [
        ("https://example.com", KEY, "SUPABASE_URL"),
        (URL, None, "sb_publishable_"),
        (URL, "sb_secret_xxx", "saltea RLS"),
    ],
)
def test_data_api_config_validation(url: str, key: str | None, match: str) -> None:
    with pytest.raises(data_api.DataApiConfigError, match=match):
        data_api.validate(url, key)
