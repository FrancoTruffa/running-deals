"""Un tick del scheduler: procesa las capturas manuales pendientes, corre las tiendas vencidas,
evalúa las reglas de ofertas (alertas y empujones) y, si toca, manda el heartbeat.

Lo dispara pg_cron de Supabase cada 15 min vía workflow_dispatch (ops/supabase/tick_trigger.sql),
con el cron de GitHub de respaldo (`tick --where cloud`). También sirve a mano en la Mac.
Devuelve un `TickResult` que el workflow guarda como status/last_run.json (sin datos sensibles).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import structlog

from running_deals.capture.process import CaptureBatch
from running_deals.config import EventWindow, Where
from running_deals.offers.run import OffersResult
from running_deals.runner import Runner, RunResult
from running_deals.scheduler import Due, Schedule
from running_deals.storage.base import Storage
from running_deals.ticks import record_tick

log = structlog.get_logger()

# (ahora, forzado) -> "sent" | "dry-run" | None si no tocaba
HeartbeatHook = Callable[[datetime, bool], str | None]
# ahora -> lote de capturas procesadas (manual_captures)
CapturesHook = Callable[[datetime], CaptureBatch]
# (ahora, evento) -> reglas de ofertas, alertas y empujones
OffersHook = Callable[[datetime, EventWindow | None], OffersResult]


@dataclass
class TickResult:
    started_at: datetime
    where: Where
    due: list[Due] = field(default_factory=list)
    results: list[RunResult] = field(default_factory=list)
    heartbeat: str | None = None
    event: str | None = None
    debug_files: int = 0  # crudos guardados en data/debug/ por fallas de parseo
    captures: CaptureBatch | None = None
    captures_error: str | None = None  # el procesamiento entero falló (las tiendas igual corren)
    offers: OffersResult | None = None
    offers_error: str | None = None

    @property
    def did_something(self) -> bool:
        processed = self.captures is not None and self.captures.total > 0
        offers = self.offers is not None and (self.offers.new or self.offers.closed)
        return bool(self.results) or self.heartbeat == "sent" or processed or bool(offers)

    @property
    def failed(self) -> bool:
        stores = any(r.status.value in ("blocked", "error") for r in self.results)
        captures = self.captures_error is not None or (
            self.captures is not None and self.captures.counts["error"] > 0
        )
        offers = self.offers_error is not None or bool(self.offers and self.offers.errors)
        return stores or captures or offers or (self.heartbeat or "").startswith("error")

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
            "captures": self.captures.to_status() if self.captures else None,
            "offers": self.offers.to_status() if self.offers else None,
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
    captures: CapturesHook | None = None,
    offers: OffersHook | None = None,
) -> TickResult:
    event = schedule.event_at(now)
    result = TickResult(started_at=now, where=where, event=event.name if event else None)
    if where == "cloud":
        record_tick(storage, now)  # el heartbeat avisa si hay huecos (disparador caído)
    # Capturas manuales: solo la nube las procesa (cada tick; consulta barata si no hay nada).
    if captures is not None and where == "cloud":
        try:
            result.captures = captures(now)
        except Exception as e:  # no frena las tiendas
            log.exception("procesamiento de capturas falló")
            result.captures_error = f"{type(e).__name__}: {e}"[:300]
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
    # Reglas de ofertas: solo en la nube (el token de Telegram vive en GitHub Secrets). Evalúa
    # todos los datos, Nike incluido (lo cargó el LaunchAgent).
    if offers is not None and where == "cloud":
        try:
            result.offers = offers(now, event)
        except Exception as e:  # no frena el heartbeat
            log.exception("reglas de ofertas fallaron")
            result.offers_error = f"{type(e).__name__}: {e}"[:300]
    if heartbeat is not None:
        result.heartbeat = heartbeat(now, force_heartbeat)
    return result
