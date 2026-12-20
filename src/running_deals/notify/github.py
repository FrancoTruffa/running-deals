"""Issues del repo como canal de estado y de problemas (el bot de Telegram queda para ofertas).

Usa el `GITHUB_TOKEN` del workflow (permiso `issues: write` en tick.yml) y `GITHUB_REPOSITORY`.
Como el token viaja en un header, los errores nunca muestran headers ni URLs con credenciales.

- **Estado diario:** un issue fijo ("Estado de running-deals", label `status`, pinned) cuyo cuerpo
  se reescribe una vez por día. Solo se edita, nunca se comenta (las ediciones no notifican).
- **Alertas:** un issue por tipo de problema (label `alerta`, título estable). Si ya hay uno abierto
  se actualiza el cuerpo; cuando se resuelve, se comenta "resuelto" y se cierra.
- **Revisar:** "[revisar] códigos y variantes nuevas" (label `revisar`), abierto mientras haya algo.
"""

from __future__ import annotations

import os
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

from running_deals.domain import DISPLAY_TZ
from running_deals.health import Problem

API = "https://api.github.com"
STATUS_TITLE = "Estado de running-deals"
REVIEW_TITLE = "[revisar] códigos y variantes nuevas"
LABELS = {
    "status": ("0e8a16", "Estado diario de running-deals (el tick reescribe el cuerpo)"),
    "alerta": ("d93f0b", "Problema operativo detectado por el tick"),
    "revisar": ("fbca04", "Códigos sin mapear y variantes nuevas para revisar"),
}
MAX_BODY = 60_000  # el límite de GitHub es 65 536


class GitHubError(Exception):
    pass


class GitHubIssues:
    def __init__(
        self, token: str, repo: str, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.repo = repo
        self._http = httpx.Client(
            base_url=API,
            timeout=20,
            transport=transport,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "running-deals-tick",
            },
        )
        self._labels_ok = False

    def _call(self, method: str, path: str, **kw: Any) -> Any:
        try:
            r = self._http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise GitHubError(f"{method} {path.split('?')[0]}: {type(e).__name__}") from None
        if r.status_code >= 400:
            msg = ""
            with suppress(ValueError):
                msg = str(r.json().get("message", ""))[:200]
            raise GitHubError(f"{method} {path.split('?')[0]}: HTTP {r.status_code} {msg}".strip())
        return r.json() if r.content else None

    def ensure_labels(self) -> None:
        if self._labels_ok:
            return
        have = {x["name"] for x in self._call("GET", f"/repos/{self.repo}/labels?per_page=100")}
        for name, (color, desc) in LABELS.items():
            if name not in have:
                self._call(
                    "POST",
                    f"/repos/{self.repo}/labels",
                    json={"name": name, "color": color, "description": desc},
                )
        self._labels_ok = True

    def issues(self, label: str, state: str = "open") -> list[dict[str, Any]]:
        items = self._call(
            "GET", f"/repos/{self.repo}/issues?labels={label}&state={state}&per_page=100"
        )
        return [i for i in items if "pull_request" not in i]

    def create(self, title: str, body: str, labels: list[str]) -> dict[str, Any]:
        self.ensure_labels()
        out: dict[str, Any] = self._call(
            "POST",
            f"/repos/{self.repo}/issues",
            json={"title": title, "body": body[:MAX_BODY], "labels": labels},
        )
        return out

    def edit(self, number: int, **fields: Any) -> None:
        if "body" in fields:
            fields["body"] = fields["body"][:MAX_BODY]
        self._call("PATCH", f"/repos/{self.repo}/issues/{number}", json=fields)

    def comment(self, number: int, body: str) -> None:
        self._call("POST", f"/repos/{self.repo}/issues/{number}/comments", json={"body": body})

    def pin(self, node_id: str) -> None:
        self._call(
            "POST",
            "/graphql",
            json={
                "query": "mutation($id: ID!) { pinIssue(input: {issueId: $id}) { issue { id } } }",
                "variables": {"id": node_id},
            },
        )

    def close(self) -> None:
        self._http.close()


def from_env() -> GitHubIssues | None:
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return None
    return GitHubIssues(token, repo)


# ---------------- sincronización ----------------


@dataclass
class IssuesResult:
    opened: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    resolved: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [
            f"{len(x)} {name}"
            for name, x in (
                ("abiertas", self.opened),
                ("actualizadas", self.updated),
                ("resueltas", self.resolved),
            )
            if x
        ]
        return " · ".join(parts) or "sin cambios"


def _local(ts: datetime) -> str:
    return ts.astimezone(DISPLAY_TZ).strftime("%d/%m %H:%M")


def sync_alerts(gh: GitHubIssues, problems: list[Problem], now: datetime) -> IssuesResult:
    """Un issue abierto por tipo de problema; se cierran los que ya no se cumplen."""
    res = IssuesResult()
    open_ = {i["title"]: i for i in gh.issues("alerta")}
    wanted = {p.title: p for p in problems}
    for title, p in wanted.items():
        body = f"{p.body}\n\n<sub>Detectado por el tick · tipo `{p.kind}`</sub>"
        issue = open_.get(title)
        if issue is None:
            gh.create(title, body, ["alerta"])
            res.opened.append(title)
        elif (issue.get("body") or "") != body:
            gh.edit(issue["number"], body=body)
            res.updated.append(title)
    for title, issue in open_.items():
        if title not in wanted:
            gh.comment(issue["number"], f"Resuelto ({_local(now)}): la condición ya no se cumple.")
            gh.edit(issue["number"], state="closed", state_reason="completed")
            res.resolved.append(title)
    return res


def _find(gh: GitHubIssues, label: str, title: str) -> dict[str, Any] | None:
    return next((i for i in gh.issues(label, state="all") if i["title"] == title), None)


def status_body(text: str, history: list[dict[str, str]]) -> str:
    """Estado actual + historial de los últimos 30 días colapsado (sin el día de hoy)."""
    while True:
        body = f"{text}\n"
        if history:
            days = "\n\n".join(f"**{h['date']}**\n\n```text\n{h['text']}\n```" for h in history)
            body += (
                "\n<details><summary>Historial (últimos 30 días)</summary>\n\n"
                + days
                + "\n</details>"
            )
        if len(body) <= MAX_BODY or not history:
            return body
        history = history[:-1]  # sobra: se va el día más viejo


def sync_status(gh: GitHubIssues, body: str) -> str:
    issue = _find(gh, "status", STATUS_TITLE)
    if issue is None:
        created = gh.create(STATUS_TITLE, body, ["status"])
        with suppress(GitHubError):  # fijarlo es cosmético: se puede hacer a mano
            gh.pin(created["node_id"])
        return "creado"
    if issue.get("state") != "open":
        gh.edit(issue["number"], state="open")
    gh.edit(issue["number"], body=body)
    return "actualizado"


def sync_review(gh: GitHubIssues, body: str | None) -> str:
    issue = _find(gh, "revisar", REVIEW_TITLE)
    if body is None:
        if issue is not None and issue.get("state") == "open":
            gh.edit(issue["number"], state="closed", state_reason="completed")
            return "cerrado"
        return "nada"
    if issue is None:
        gh.create(REVIEW_TITLE, body, ["revisar"])
        return "creado"
    if issue.get("state") != "open" or (issue.get("body") or "") != body:
        gh.edit(issue["number"], body=body, state="open")
        return "actualizado"
    return "sin cambios"
