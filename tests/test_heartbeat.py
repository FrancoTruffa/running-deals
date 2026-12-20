"""Heartbeat y cliente de Telegram (httpx.MockTransport: sin red)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from running_deals import heartbeat
from running_deals.config import StoresConfig, load_schedule
from running_deals.domain import CollectorReport, Listing, ListingStatus, RunStatus
from running_deals.notify.telegram import TelegramClient, TelegramError
from running_deals.scheduler import Schedule
from running_deals.storage.sqlite import SqliteStorage

NOW = datetime(2026, 12, 16, 0, 5, tzinfo=UTC)  # 21:05 del 15/12 en Córdoba
AUTO = ["newsport", "nike", "dexter", "moov", "stockcenter"]
TOKEN = "123456:SECRETO"


def _run(st: SqliteStorage, store: str, status: RunStatus, ago_h: float) -> None:
    ts = NOW - timedelta(hours=ago_h)
    rid = st.start_run(store, ts)
    st.finish_run(
        rid,
        ts,
        status,
        n_listings=1,
        n_snapshots=1,
        n_requests=1,
        error=None,
        report=CollectorReport(),
    )


class Recorder:
    def __init__(self, response: dict[str, Any] | None = None, status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self.response = response or {"ok": True, "result": {}}
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.response)

    @property
    def texts(self) -> list[str]:
        return [json.loads(r.content)["text"] for r in self.requests]


def _client(rec: Recorder, chat: str | None = "42") -> TelegramClient:
    return TelegramClient(TOKEN, chat, transport=httpx.MockTransport(rec))


def test_build_summary(storage: SqliteStorage, stores: StoresConfig) -> None:
    for h in (1, 4, 7):
        _run(storage, "newsport", RunStatus.OK, h)
    _run(storage, "dexter", RunStatus.BLOCKED, 2)
    _run(storage, "moov", RunStatus.OK, 30)  # fuera de las 24 h
    _run(storage, "nike", RunStatus.OK, 30)  # local: más de 24 h -> ¿Mac apagada?
    storage.upsert_listing(
        Listing("dexter", "X", "u", "t", "JR9999", "adidas", None, ListingStatus.UNMAPPED),
        NOW - timedelta(hours=2),
    )
    hb = heartbeat.build(storage, stores, load_schedule(), NOW, automatic=AUTO)
    text = hb.text
    assert "resumen 15/12 21:05" in text
    assert "newsport (cloud/local): 3 ok — última ok hace 60 min" in text
    assert "dexter (cloud/local): 1 blocked — última ok nunca ⚠️" in text
    assert "moov (cloud/local): 0 corridas — última ok hace 30 h ⚠️ sin corridas" in text
    assert (
        "nike (local): 0 corridas — última ok hace 30 h ⚠️ sin corrida ok en 24 h "
        "(¿Mac apagada o dormida?)" in text
    )
    assert "Códigos nuevos sin mapear: JR9999" in text
    assert "MB de 500 MB" in text
    assert hb.warnings == 4 and "⚠️ 4 advertencias" in text.splitlines()[1]


def test_db_size_warning_over_80_percent(
    storage: SqliteStorage, stores: StoresConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage, "db_size_bytes", lambda: 410_000_000)
    text = heartbeat.build(storage, stores, load_schedule(), NOW, automatic=[]).text
    assert "Base: 410.0 MB de 500 MB (82 %) ⚠️ pasa el 80 %" in text
    monkeypatch.setattr(storage, "db_size_bytes", lambda: 390_000_000)
    text = heartbeat.build(storage, stores, load_schedule(), NOW, automatic=[]).text
    assert "(78 %)" in text and "⚠️" not in text


def test_maybe_send_once_per_day(storage: SqliteStorage, stores: StoresConfig) -> None:
    sched = Schedule(load_schedule())
    rec = Recorder()

    def send(now: datetime, force: bool = False) -> str | None:
        return heartbeat.maybe_send(
            storage,
            stores,
            sched.cfg,
            now,
            automatic=AUTO,
            client=_client(rec),
            force=force,
            is_due=sched.heartbeat_due(now, storage.kv_get(heartbeat.KV_KEY)),
            local_date=sched.local_date(now),
        )

    assert send(NOW - timedelta(hours=1)) is None  # 20:05: todavía no
    assert send(NOW) == "sent"
    assert send(NOW + timedelta(minutes=15)) is None  # ya se mandó hoy
    assert send(NOW + timedelta(minutes=30), force=True) == "sent"
    assert send(NOW + timedelta(days=1)) == "sent"
    assert len(rec.texts) == 3 and rec.texts[0].startswith("running-deals · resumen")


def test_maybe_send_without_telegram_does_not_mark(
    storage: SqliteStorage, stores: StoresConfig
) -> None:
    sched = Schedule(load_schedule())
    res = heartbeat.maybe_send(
        storage,
        stores,
        sched.cfg,
        NOW,
        automatic=AUTO,
        client=None,
        is_due=True,
        local_date="2026-12-15",
    )
    assert res is not None and "sin Telegram" in res
    assert storage.kv_get(heartbeat.KV_KEY) is None


def test_telegram_send_payload() -> None:
    rec = Recorder()
    _client(rec).send("hola")
    (req,) = rec.requests
    assert req.url.path == f"/bot{TOKEN}/sendMessage"
    assert json.loads(req.content) == {
        "chat_id": "42",
        "text": "hola",
        "disable_web_page_preview": True,
    }
    _client(rec).send("x" * 5000)
    assert len(rec.texts[-1]) == 4000


def test_telegram_errors_never_leak_token() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"no se pudo conectar a {request.url}")

    with pytest.raises(TelegramError) as e:
        TelegramClient(TOKEN, "42", transport=httpx.MockTransport(boom)).send("x")
    assert TOKEN not in str(e.value) and "SECRETO" not in repr(e.value)
    assert e.value.__cause__ is None  # no encadena la excepción con la URL

    rec = Recorder({"ok": False, "description": "Unauthorized"}, status=401)
    with pytest.raises(TelegramError, match="HTTP 401 Unauthorized") as e2:
        _client(rec).send("x")
    assert TOKEN not in str(e2.value)


def test_telegram_chats_from_updates() -> None:
    rec = Recorder(
        {
            "ok": True,
            "result": [
                {"message": {"chat": {"id": 42, "first_name": "Ana", "type": "private"}}},
                {"message": {"chat": {"id": 42, "first_name": "Ana", "type": "private"}}},
                {"channel_post": {"chat": {"id": -100, "title": "Canal", "type": "channel"}}},
                {"edited_message": {}},
            ],
        }
    )
    chats = _client(rec, chat=None).chats()
    assert [(c.id, c.name) for c in chats] == [(42, "Ana"), (-100, "Canal")]
