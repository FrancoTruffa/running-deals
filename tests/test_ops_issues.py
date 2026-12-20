"""Issues de estado, alertas y revisar contra un GitHub falso en memoria; ping a healthchecks.io.
Sin red: httpx.MockTransport."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest

from running_deals import heartbeat
from running_deals.config import StoresConfig, TrackedConfig, load_schedule
from running_deals.domain import RunStatus
from running_deals.health import Problem
from running_deals.notify import healthchecks
from running_deals.notify.github import (
    REVIEW_TITLE,
    STATUS_TITLE,
    GitHubError,
    GitHubIssues,
    status_body,
    sync_alerts,
)
from running_deals.ops import run_ops
from running_deals.storage.sqlite import SqliteStorage
from tests.test_heartbeat import NOW, _run

AUTO = ["newsport", "nike", "dexter", "moov", "stockcenter"]


class FakeGitHub:
    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.comments: list[tuple[int, str]] = []
        self.labels: set[str] = set()
        self.pinned: list[str] = []
        self.calls: list[str] = []
        self.auth: set[str] = set()

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.auth.add(req.headers.get("authorization", ""))
        path, method = req.url.path, req.method
        self.calls.append(f"{method} {path}")
        body = json.loads(req.content) if req.content else {}
        if path.endswith("/labels") and method == "GET":
            return httpx.Response(200, json=[{"name": n} for n in self.labels])
        if path.endswith("/labels") and method == "POST":
            self.labels.add(body["name"])
            return httpx.Response(201, json=body)
        if path.endswith("/issues") and method == "GET":
            label, state = req.url.params["labels"], req.url.params["state"]
            out = [
                i for i in self.issues.values()
                if label in i["labels"] and (state == "all" or i["state"] == state)
            ]  # fmt: skip
            return httpx.Response(200, json=out)
        if path.endswith("/issues") and method == "POST":
            n = len(self.issues) + 1
            self.issues[n] = {"number": n, "node_id": f"I_{n}", "state": "open", **body}
            return httpx.Response(201, json=self.issues[n])
        if "/comments" in path:
            self.comments.append((int(path.split("/")[-2]), body["body"]))
            return httpx.Response(201, json={})
        if "/issues/" in path and method == "PATCH":
            n = int(path.split("/")[-1])
            self.issues[n].update(body)
            return httpx.Response(200, json=self.issues[n])
        if path == "/graphql":
            self.pinned.append(body["variables"]["id"])
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(404, json={"message": "Not Found"})

    def client(self) -> GitHubIssues:
        return GitHubIssues("ghs_test", "me/repo", transport=httpx.MockTransport(self.handler))

    def by_title(self, title: str) -> dict[str, Any]:
        return next(i for i in self.issues.values() if i["title"] == title)


P_NIKE = Problem("stale:nike", "[alerta] Nike Argentina sin correr", "Sin corrida ok")


def test_alert_issue_lifecycle() -> None:
    fake = FakeGitHub()
    gh = fake.client()
    res = sync_alerts(gh, [P_NIKE], NOW)
    assert res.opened == [P_NIKE.title] and fake.labels == {"status", "alerta", "revisar"}
    (issue,) = fake.issues.values()
    assert issue["labels"] == ["alerta"] and issue["state"] == "open"
    # mismo problema: no abre otro ni edita si el cuerpo no cambió
    res = sync_alerts(gh, [P_NIKE], NOW + timedelta(minutes=15))
    assert res.summary() == "sin cambios" and len(fake.issues) == 1
    # cambia el detalle: edita el mismo issue
    changed = Problem(P_NIKE.kind, P_NIKE.title, "Sin corrida ok (2 sin terminar)")
    assert sync_alerts(gh, [changed], NOW).updated == [P_NIKE.title]
    assert "2 sin terminar" in issue["body"] and len(fake.issues) == 1
    # se resuelve: comenta y cierra
    res = sync_alerts(gh, [], NOW)
    assert res.resolved == [P_NIKE.title]
    assert issue["state"] == "closed" and fake.comments[0][1].startswith("Resuelto (15/12 21:05)")
    # vuelve: abre uno nuevo (el cerrado queda como historia)
    sync_alerts(gh, [P_NIKE], NOW)
    assert len(fake.issues) == 2
    assert fake.auth == {"Bearer ghs_test"}


def test_github_errors_do_not_leak_token() -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "Resource not accessible by integration"})

    gh = GitHubIssues("ghs_secret", "me/repo", transport=httpx.MockTransport(boom))
    with pytest.raises(GitHubError) as e:
        gh.issues("alerta")
    assert "ghs_secret" not in str(e.value) and "HTTP 403" in str(e.value)


def test_status_body_history_and_limit() -> None:
    hist = [{"date": f"2026-12-{d:02d}", "text": "x" * 3000} for d in range(25, 0, -1)]
    body = status_body("hoy", hist)  # 75 000 caracteres: se van los días más viejos
    assert body.startswith("hoy\n") and "<details><summary>Historial" in body
    assert len(body) <= 60_000 and "2026-12-25" in body and "2026-12-01" not in body


def _ops(st: SqliteStorage, stores: StoresConfig, tracked: TrackedConfig, gh: GitHubIssues | None,
         now: Any = NOW, *, force: bool = False, tg: Any = None) -> str | None:  # fmt: skip
    from running_deals.scheduler import Schedule

    sched = Schedule(load_schedule())
    return run_ops(st, stores, sched.cfg, tracked, now, automatic=AUTO, gh=gh, telegram=tg,
                   daily_due=sched.heartbeat_due, force_daily=force)  # fmt: skip


def test_run_ops_daily_status_issue_and_alerts(
    storage: SqliteStorage, stores: StoresConfig, tracked: TrackedConfig
) -> None:
    fake = FakeGitHub()
    gh = fake.client()
    for s in ("newsport", "dexter", "moov", "stockcenter"):
        _run(storage, s, RunStatus.OK, 1)
    _run(storage, "nike", RunStatus.OK, 47)
    # 21:05 en Córdoba: toca el estado diario
    assert _ops(storage, stores, tracked, gh) == "sent"
    status = fake.by_title(STATUS_TITLE)
    assert status["labels"] == ["status"] and fake.pinned == [status["node_id"]]
    assert "```text\nrunning-deals · resumen 15/12 21:05" in status["body"]
    assert (
        "adidas nunca capturados y sin URL: Adios Pro 5, Evo SL 2, Evo SL ATR" in (status["body"])
    )
    assert fake.by_title("[alerta] Nike Argentina sin correr")["state"] == "open"
    assert storage.kv_get(heartbeat.KV_KEY) == "2026-12-15"
    # 15 min después: no reescribe el estado (una vez por día), las alertas siguen igual
    n_edits = sum(c.startswith("PATCH") for c in fake.calls)
    assert _ops(storage, stores, tracked, gh, NOW + timedelta(minutes=15)) is None
    assert sum(c.startswith("PATCH") for c in fake.calls) == n_edits
    # al día siguiente: edita el mismo issue (nunca comenta) y suma el historial
    assert _ops(storage, stores, tracked, gh, NOW + timedelta(days=1)) == "sent"
    assert len([i for i in fake.issues.values() if i["title"] == STATUS_TITLE]) == 1
    assert "<details><summary>Historial" in status["body"] and "**2026-12-15**" in status["body"]
    assert all(n != status["number"] for n, _ in fake.comments)


def test_run_ops_review_issue(
    storage: SqliteStorage, stores: StoresConfig, tracked: TrackedConfig
) -> None:
    from dataclasses import replace

    from running_deals.domain import ListingStatus
    from tests.test_storage import _listing

    storage.upsert_listing(
        replace(
            _listing("P9", "KK0311"),
            status=ListingStatus.UNMAPPED,
            model_name=None,
            suggested_model="adidas Adizero Evo SL ATR",
        ),  # fmt: skip
        NOW - timedelta(hours=2),
    )
    fake = FakeGitHub()
    _ops(storage, stores, tracked, fake.client(), force=True)
    review = fake.by_title(REVIEW_TITLE)
    assert (
        "`KK0311` · newsport" in review["body"]
        and "sugerido: adidas Adizero Evo SL ATR" in (review["body"])
    )
    assert review["labels"] == ["revisar"]


def test_run_ops_without_github_and_telegram_off(
    storage: SqliteStorage, stores: StoresConfig, tracked: TrackedConfig
) -> None:
    class Tg:
        sent: list[str] = []

        def send(self, text: str) -> None:
            self.sent.append(text)

    assert _ops(storage, stores, tracked, None) == "sent"  # local: sin issues, no falla
    tg = Tg()
    _ops(storage, stores, tracked, None, NOW + timedelta(days=1), tg=tg)
    assert len(tg.sent) == 1  # con RD_HEARTBEAT_TELEGRAM=true el CLI pasa el cliente


def test_run_ops_github_error_retries_next_tick(
    storage: SqliteStorage, stores: StoresConfig, tracked: TrackedConfig
) -> None:
    gh = GitHubIssues("t", "me/repo", transport=httpx.MockTransport(
        lambda r: httpx.Response(500, json={"message": "boom"})))  # fmt: skip
    res = _ops(storage, stores, tracked, gh)
    assert res is not None and res.startswith("error: issues de alerta")
    assert storage.kv_get(heartbeat.KV_KEY) is None  # se reintenta en el próximo tick


def test_heartbeat_telegram_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from running_deals.ops import heartbeat_telegram_enabled

    monkeypatch.delenv("RD_HEARTBEAT_TELEGRAM", raising=False)
    assert not heartbeat_telegram_enabled()
    monkeypatch.setenv("RD_HEARTBEAT_TELEGRAM", "true")
    assert heartbeat_telegram_enabled()


def test_healthchecks_ping(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, text="OK")

    monkeypatch.delenv(healthchecks.ENV, raising=False)
    assert healthchecks.ping(transport=httpx.MockTransport(ok)) == "sin HEALTHCHECKS_PING_URL"
    assert seen == []
    monkeypatch.setenv(healthchecks.ENV, "https://hc-ping.com/secret-uuid")
    assert healthchecks.ping(transport=httpx.MockTransport(ok)) == "ok"
    assert seen == ["https://hc-ping.com/secret-uuid"]

    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("x")

    res = healthchecks.ping(transport=httpx.MockTransport(down))
    assert res == "error: ConnectError" and "secret" not in res
