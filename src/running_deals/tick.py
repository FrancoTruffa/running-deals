"""Un tick del scheduler: corre las tiendas vencidas y, si toca, manda el heartbeat.

Lo dispara GitHub Actions cada 15 min (`tick --where cloud`). También sirve a mano en la Mac.
Devuelve un `TickResult` que el workflow guarda como status/last_run.json (sin datos sensibles).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import structlog

from running_deals.config import Where
from running_deals.runner import Runner, RunResult
from running_deals.scheduler import Due, Schedule
from running_deals.storage.base import Storage

log = structlog.get_logger()

# (ahora, forzado) -> "sent" | "dry-run" | None si no tocaba
HeartbeatHook = Callable[[datetime, bool], str | None]


@dataclass
class TickResult:
    started_at: datetime
    where: Where
    due: list[Due] = field(default_factory=list)
    results: list[RunResult] = field(default_factory=list)
    heartbeat: str | None = None
    event: str | None = None
    debug_files: int = 0  # crudos guardados en data/debug/ por fallas de parseo

    @property
    def did_something(self) -> bool:
        return bool(self.results) or self.heartbeat == "sent"

    def to_status(self, github_run_id: str | None = None) -> dict[str, Any]:
        """Estado chico para la rama `status`: nada sensible (sin URLs de base ni tokens)."""
        return {
            "ts": self.started_at.isoformat(timespec="seconds"),
            "github_run_id": github_run_id,
            "where": self.where,
            "event": self.event,
            "stores": {
                r.store: {
                    "status": r.status.value,
                    "listings": r.n_listings,
                    "snapshots_new": r.n_snapshots,
                    "snapshots_unchanged": r.n_unchanged,
                    "requests": r.n_requests,
                }
                for r in self.results
            },
            "heartbeat": self.heartbeat,
            "debug_files": self.debug_files,
        }


async def run_tick(
    runner: Runner,
    storage: Storage,
    schedule: Schedule,
    *,
    where: Where,
    now: datetime,
    force_stores: Sequence[str] = (),
    heartbeat: HeartbeatHook | None = None,
    force_heartbeat: bool = False,
) -> TickResult:
    event = schedule.event_at(now)
    result = TickResult(started_at=now, where=where, event=event.name if event else None)
    for key in runner.runnable_stores(where=where):
        if key in force_stores:
            result.due.append(Due(key, "forzada a mano"))
            continue
        due = schedule.due(key, runner.stores.stores[key], storage.last_run_started(key), now)
        if due is not None:
            result.due.append(due)
    unknown = set(force_stores) - {d.store for d in result.due}
    if unknown:
        # pedida a mano pero no corre en este lugar (p. ej. nike en cloud): error explícito
        for key in sorted(unknown):
            runner.runnable_stores(key, where=where)
    for due in result.due:
        log.info("tienda vencida", store=due.store, reason=due.reason)
        result.results.append(await runner.run_store(due.store))
    result.debug_files = len(runner.raw.debug_saved)
    if heartbeat is not None:
        result.heartbeat = heartbeat(now, force_heartbeat)
    return result
