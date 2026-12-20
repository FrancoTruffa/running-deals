"""Orquesta discover + snapshot por tienda.

Cada tienda está aislada: si una falla, las demás siguen.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import structlog

from running_deals.collectors.base import Collector, CollectorError
from running_deals.collectors.sfcc import SfccCollector
from running_deals.collectors.vtex import VtexCollector
from running_deals.config import StoreConfig, StoresConfig, TrackedConfig, Where
from running_deals.domain import (
    DISPLAY_TZ,
    CollectorReport,
    Listing,
    ListingStatus,
    RunStatus,
)
from running_deals.env import in_github_actions
from running_deals.http.blocking import BlockedError
from running_deals.http.limiter import DomainLimiter
from running_deals.http.transport import (
    BaseTransport,
    HttpxTransport,
    PlaywrightTransport,
    RobotsDisallowedError,
)
from running_deals.sizing import SizeNormalizer
from running_deals.storage.base import Storage
from running_deals.storage.raw import RawStore

log = structlog.get_logger()

ABANDON_AFTER = timedelta(hours=1)  # una corrida sin terminar más vieja que esto quedó colgada

TransportFactory = Callable[[str, StoreConfig, DomainLimiter], BaseTransport]
Clock = Callable[[], datetime]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def default_transport(
    store: str, cfg: StoreConfig, limiter: DomainLimiter, *, defaults: StoresConfig
) -> BaseTransport:
    d = defaults.defaults
    if cfg.transport == "httpx":
        return HttpxTransport(
            cfg.base_url, limiter, timeout_s=d.timeout_s, max_retries=d.max_retries
        )
    if cfg.transport == "playwright":
        return PlaywrightTransport(
            cfg.base_url,
            limiter,
            timeout_s=d.timeout_s,
            max_retries=d.max_retries,
            headless=cfg.headless,
        )
    raise ValueError(f"{store}: transporte sin collector ({cfg.transport})")


COLLECTORS: dict[str, type[VtexCollector] | type[SfccCollector]] = {
    "vtex": VtexCollector,
    "sfcc": SfccCollector,
}


@dataclass
class RunResult:
    store: str
    run_id: int
    status: RunStatus
    n_listings: int = 0
    n_snapshots: int = 0  # snapshots insertados (solo cambios)
    n_unchanged: int = 0  # talles observados sin cambios (quedan en observations)
    n_gone: int = 0  # talles que dejaron de aparecer -> in_stock=false
    n_requests: int = 0
    error: str | None = None
    report: CollectorReport = field(default_factory=CollectorReport)


class Runner:
    def __init__(
        self,
        *,
        stores: StoresConfig,
        tracked: TrackedConfig,
        sizes: SizeNormalizer,
        storage: Storage,
        raw: RawStore,
        transport_factory: TransportFactory | None = None,
        clock: Clock = _utcnow,
        in_event: Callable[[datetime], bool] = lambda _ts: False,
        event_interval: timedelta | None = None,
    ) -> None:
        self.stores = stores
        self.tracked = tracked
        self.sizes = sizes
        self.storage = storage
        self.raw = raw
        self.clock = clock
        self.in_event = in_event  # ventanas de evento (config/schedule.yaml)
        self.event_interval = event_interval
        d = stores.defaults
        self.limiter = DomainLimiter(d.min_interval_s, d.jitter_s)
        self.transport_factory = transport_factory or (
            lambda s, c, lim: default_transport(s, c, lim, defaults=stores)
        )

    def runnable_stores(self, only: str | None = None, *, where: Where = "local") -> list[str]:
        """Tiendas con collector que pueden correr en `where` (según `runs_in`).

        En GitHub Actions solo se acepta `cloud`, y una tienda sin `cloud` en `runs_in` no corre
        ni pidiéndola con --store (Nike nunca se intenta desde la nube).
        """
        if in_github_actions() and where != "cloud":
            raise ValueError("en GitHub Actions solo se corre con --where cloud")
        automatic = [
            k for k, c in self.stores.stores.items() if c.enabled and c.platform in COLLECTORS
        ]
        if only is not None:
            if only not in self.stores.stores:
                raise KeyError(f"tienda desconocida: {only}")
            if only not in automatic:
                raise ValueError(f"{only} no tiene collector automático (o está deshabilitada)")
            runs_in = self.stores.stores[only].runs_in
            if where not in runs_in:
                raise ValueError(f"{only} no corre en {where} (runs_in: {', '.join(runs_in)})")
            return [only]
        return [k for k in automatic if where in self.stores.stores[k].runs_in]

    async def run_all(
        self,
        only: str | None = None,
        *,
        snapshots: bool = True,
        force: bool = False,
        where: Where = "local",
    ) -> list[RunResult]:
        results = []
        # antes de mirar min_interval_hours: una corrida colgada no tiene que frenar la próxima
        self._abandon_stale()
        for store in self.runnable_stores(only, where=where):
            wait = None if force else self.too_soon(store)
            if wait is not None:
                log.info("tienda omitida por min_interval_hours", store=store, reason=wait)
                results.append(
                    RunResult(store=store, run_id=0, status=RunStatus.SKIPPED, error=wait)
                )
                continue
            results.append(await self.run_store(store, snapshots=snapshots))
        return results

    def _abandon_stale(self) -> None:
        now = self.clock()
        abandoned = self.storage.abandon_stale_runs(now - ABANDON_AFTER, now)
        if abandoned:
            log.warning("corridas sin terminar marcadas abandoned", runs=abandoned)

    def too_soon(self, store: str) -> str | None:
        """Motivo para no correr la tienda todavía, o None si se puede."""
        hours = self.stores.stores[store].min_interval_hours
        now = self.clock()
        if hours is None:
            return None
        gap = timedelta(hours=hours)
        if self.in_event(now):
            # en eventos manda el intervalo de evento (más corto), no el mínimo de la tienda
            if self.event_interval is None:
                return None
            gap = self.event_interval
        last = self.storage.last_run_started(store)
        if last is None:
            return None
        next_at = last + gap
        if now >= next_at:
            return None
        local = next_at.astimezone(DISPLAY_TZ).strftime("%d/%m %H:%M")
        mins = int(gap.total_seconds() // 60)
        span = f"{mins // 60} h" if mins % 60 == 0 else f"{mins} min"
        return f"última corrida hace menos de {span}; próxima desde {local} (o --force)"

    async def run_store(self, store: str, *, snapshots: bool = True) -> RunResult:
        cfg = self.stores.stores[store]
        now = self.clock()
        self._abandon_stale()
        run_id = self.storage.start_run(store, now)
        result = RunResult(store=store, run_id=run_id, status=RunStatus.OK)
        seq = 0

        def sink(label: str, body: str) -> str:
            nonlocal seq
            seq += 1
            return self.raw.save(store, run_id, seq, label, body, self.clock())

        transport = self.transport_factory(store, cfg, self.limiter)
        limit = cfg.max_run_minutes
        try:
            # tope duro: al vencer se cancela todo y el `async with` cierra el navegador
            async with asyncio.timeout(limit * 60 if limit else None), transport:
                collector = COLLECTORS[cfg.platform](
                    store,
                    cfg,
                    transport,
                    self.sizes,
                    self.tracked,
                    sink,
                    max_pages=self.stores.defaults.max_pages,
                    now=self.clock,
                )
                await self._collect(collector, cfg, result, snapshots=snapshots)
                result.report = collector.report
        except TimeoutError:
            result.status = RunStatus.ERROR
            result.error = f"timeout: la corrida pasó {limit:g} min (se cerró el navegador)"
            log.error("timeout de la corrida", store=store, minutes=limit)
        except BlockedError as e:
            result.status, result.error = RunStatus.BLOCKED, str(e)
            log.warning("tienda bloqueada", store=store, reason=str(e))
        except RobotsDisallowedError as e:
            result.status, result.error = RunStatus.ERROR, f"robots.txt: {e}"
            log.error("robots.txt", store=store, error=str(e))
        except Exception as e:  # noqa: BLE001 - aislar la tienda; queda registrado en runs
            result.status, result.error = RunStatus.ERROR, f"{type(e).__name__}: {e}"
            log.exception("error en tienda", store=store)
            self.raw.keep_for_debug(store, result.error)
        finally:
            result.n_requests = transport.requests_made
            self._finish(run_id, result)
        log.info(
            "corrida terminada",
            store=store,
            status=result.status.value,
            listings=result.n_listings,
            snapshots=result.n_snapshots,
            unchanged=result.n_unchanged,
            requests=result.n_requests,
        )
        return result

    def _finish(self, run_id: int, result: RunResult) -> None:
        """Cierra la corrida. Si la conexión a la base se cortó en el medio (Mac dormida, pooler),
        reconecta y reintenta una vez: si no, la corrida queda sin terminar."""
        args = dict(
            n_listings=result.n_listings,
            n_snapshots=result.n_snapshots,
            n_requests=result.n_requests,
            error=result.error,
            report=result.report,
        )
        try:
            self.storage.finish_run(run_id, self.clock(), result.status, **args)  # type: ignore[arg-type]
        except Exception as e:  # noqa: BLE001 - se reintenta con una conexión nueva
            log.warning("finish_run falló; reconecto", error=f"{type(e).__name__}: {e}")
            self.storage.ensure_connection()
            if result.status == RunStatus.OK:
                result.status = RunStatus.ERROR
                result.error = f"se cortó la conexión a la base: {type(e).__name__}"
                args["error"] = result.error
            self.storage.finish_run(run_id, self.clock(), result.status, **args)  # type: ignore[arg-type]

    async def _collect(
        self, collector: Collector, cfg: StoreConfig, result: RunResult, *, snapshots: bool
    ) -> None:
        found: dict[str, Listing] = {}
        errors: list[str] = []
        for model in self.tracked.models:
            if model.brand not in cfg.brands:
                continue
            try:
                for listing in await collector.discover(model):
                    found.setdefault(listing.store_product_id, listing)
            except CollectorError as e:
                errors.append(f"{model.name}: {e}")
                log.error("discover falló", store=collector.store, model=model.name, error=str(e))
                self.raw.keep_for_debug(collector.store, f"discover {model.name}: {e}")

        ids: dict[str, int] = {}
        for pid, listing in found.items():
            ids[pid] = self.storage.upsert_listing(listing, self.clock())
        result.n_listings = len(found)

        if snapshots:
            # listings mapeados ya conocidos que no salieron hoy: se intentan por su URL
            for stored in self.storage.listings(collector.store):
                lst = stored.listing
                if lst.store_product_id not in found and lst.status is ListingStatus.MAPPED:
                    found[lst.store_product_id] = lst
                    ids[lst.store_product_id] = stored.id
            for pid, listing in found.items():
                try:
                    snaps = await collector.snapshot(listing)
                except CollectorError as e:
                    errors.append(f"{listing.style_code}: {e}")
                    self.raw.keep_for_debug(collector.store, f"snapshot {listing.style_code}: {e}")
                    continue
                w = self.storage.insert_snapshots(ids[pid], result.run_id, snaps, self.clock())
                result.n_snapshots += w.inserted
                result.n_unchanged += w.unchanged
                result.n_gone += w.gone

        if errors:
            collector.report.notes.extend(errors)
            result.status = (
                RunStatus.PARTIAL
                if (result.n_listings or result.n_snapshots or result.n_unchanged)
                else RunStatus.ERROR
            )
            result.error = "; ".join(errors)[:2000]
