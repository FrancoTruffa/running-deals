"""Interfaz de storage (repositorio). Los collectors no la conocen: solo el runner y la CLI.

Implementaciones: `SqliteStorage` (tests y uso local) y `PostgresStorage` (Supabase), ambas sobre
`storage/sql.py`. Se elige con `open_storage()` (ver `storage/__init__.py`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from running_deals.config import StoreConfig, TrackedModel
from running_deals.domain import CollectorReport, Listing, PriceSnapshot, RunStatus


@dataclass(frozen=True)
class StoredListing:
    id: int
    listing: Listing


@dataclass(frozen=True)
class HistoryRow:
    ts: datetime
    store: str
    style_code: str | None
    title: str
    size_raw: str
    size_system: str
    color_name: str | None
    size_us: str | None
    list_price: int
    sale_price: int
    in_stock: bool
    stock_qty: int | None


@dataclass(frozen=True)
class SnapshotWrite:
    """Resultado de guardar los talles de un listing en una corrida."""

    inserted: int  # filas nuevas (cambios + talles que desaparecieron)
    unchanged: int  # talles iguales al último snapshot: solo quedan en observations
    gone: int  # talles que tenían stock y ya no aparecen -> snapshot in_stock=false


@dataclass(frozen=True)
class RunRow:
    id: int
    store: str
    started_at: datetime
    finished_at: datetime | None
    status: str | None
    n_listings: int
    n_snapshots: int
    n_requests: int
    error: str | None


CaptureStatus = Literal["pending", "processing", "processed", "duplicate", "rejected", "error"]
CAPTURE_STATUSES: tuple[CaptureStatus, ...] = (
    "pending",
    "processing",
    "processed",
    "duplicate",
    "rejected",
    "error",
)


@dataclass(frozen=True)
class CaptureRow:
    """Una fila de manual_captures (lo que mandó el userscript + el resultado del proceso)."""

    id: int
    received_at: datetime
    url: str
    style_code: str
    payload: dict[str, Any] | None
    script_version: str
    status: str
    processed_at: datetime | None = None
    run_id: int | None = None
    n_snapshots: int | None = None
    sale_price: int | None = None
    list_price: int | None = None
    my_size: str | None = None
    error: str | None = None
    raw_ref: str | None = None
    model_name: str | None = None


@dataclass(frozen=True)
class UnlinkedCode:
    style_code: str
    model_name: str  # modelo de tracked.yaml del que se desvinculó
    reason: str
    created_at: datetime


@dataclass(frozen=True)
class VariantRow:
    """Listing sin mapear de una variante excluida (ej. Evo SL Woven) y su último precio de lista"""

    suggested_new_model: str
    store: str
    style_code: str | None
    title: str
    color_name: str | None
    first_seen: datetime
    list_price: int | None


@dataclass(frozen=True)
class RulePoint:
    """Un snapshot de un listing mapeado, con lo que necesitan las reglas de ofertas."""

    listing_id: int
    snapshot_id: int
    ts: datetime
    store: str
    store_kind: str
    url: str
    style_code: str | None
    color_name: str | None
    model_name: str
    brand: str
    last_seen: datetime
    size_raw: str
    size_us: str | None
    list_price: int
    sale_price: int
    in_stock: bool


@dataclass(frozen=True)
class ReferenceRow:
    style_code: str
    ts: datetime
    reference_price: int
    source: str
    age_days: int


@dataclass
class AlertRow:
    created_at: datetime
    akey: str  # modelo|talle US|código
    model_name: str
    size_us: str
    style_code: str
    color_name: str | None
    rules: list[str]
    flags: list[str]
    sale_price: int
    list_price: int
    reference_price: int | None
    reference_source: str | None
    price_since: datetime
    stores: list[dict[str, str]]  # [{store, url, size_raw, since}]
    details: dict[str, Any] = field(default_factory=dict)  # min_90, median_60, colors_list...
    sent_at: datetime | None = None
    closed_at: datetime | None = None
    id: int | None = None


@dataclass(frozen=True)
class CaptureStats:
    by_status: dict[str, int]  # capturas recibidas en la ventana, por estado
    oldest_pending: (
        datetime | None
    )  # pendiente más vieja (cualquier fecha): cron parado si es vieja


class Storage(Protocol):
    def init_schema(self) -> None: ...
    def sync_models(self, models: list[TrackedModel]) -> None: ...
    def sync_stores(self, stores: dict[str, StoreConfig]) -> None: ...

    def start_run(self, store: str, ts: datetime) -> int: ...
    def finish_run(
        self,
        run_id: int,
        ts: datetime,
        status: RunStatus,
        *,
        n_listings: int,
        n_snapshots: int,
        n_requests: int,
        error: str | None,
        report: CollectorReport,
    ) -> None: ...

    def upsert_listing(self, listing: Listing, ts: datetime) -> int: ...
    def insert_snapshots(
        self,
        listing_id: int,
        run_id: int,
        snaps: list[PriceSnapshot],
        ts: datetime,
        *,
        source: str = "collector",
        mark_missing: bool = True,
    ) -> SnapshotWrite: ...
    def listings(self, store: str | None = None) -> list[StoredListing]: ...

    def map_code(self, code: str, model_name: str) -> int: ...
    def history(
        self,
        model_name: str,
        *,
        size_us: str | None = None,
        store: str | None = None,
        limit: int = 200,
    ) -> list[HistoryRow]: ...
    def last_run_started(self, store: str) -> datetime | None: ...
    def last_runs(self, limit: int = 20) -> list[RunRow]: ...
    def runs_since(self, since: datetime) -> list[RunRow]: ...
    def last_ok_run(self, store: str) -> datetime | None: ...
    def unmapped_since(self, since: datetime) -> list[StoredListing]: ...

    def unlink_code(self, code: str, model_name: str, reason: str, ts: datetime) -> bool: ...

    def relink_code(self, code: str, model_name: str) -> bool: ...

    def unlinked_codes(self, since: datetime | None = None) -> list[UnlinkedCode]: ...

    def variant_listings(self) -> list[VariantRow]: ...

    def rule_points(self) -> list[RulePoint]: ...

    def abandon_stale_runs(self, older_than: datetime, now: datetime) -> list[int]: ...

    def recent_runs(self, store: str, n: int) -> list[RunRow]: ...

    def ensure_connection(self) -> bool: ...

    def capture_urls(self) -> dict[str, str]: ...

    def captured_codes(self) -> dict[str, datetime]: ...

    def reference_rows(self) -> list[ReferenceRow]: ...

    def alerts(
        self, *, since: datetime | None = None, open_only: bool = False
    ) -> list[AlertRow]: ...

    def insert_alert(self, alert: AlertRow) -> int: ...

    def close_alerts(self, ids: list[int], ts: datetime) -> None: ...

    def mark_alerts_sent(self, ids: list[int], ts: datetime) -> None: ...
    def snapshots_since(self, since: datetime) -> int: ...
    def kv_get(self, key: str) -> str | None: ...
    def kv_set(self, key: str, value: str, ts: datetime) -> None: ...
    def db_size_bytes(self) -> int: ...

    def insert_capture(
        self,
        url: str,
        style_code: str,
        payload: dict[str, Any],
        script_version: str,
        ts: datetime,
    ) -> int: ...
    def claim_captures(
        self, now: datetime, *, limit: int = 50, stale: timedelta = ...
    ) -> list[CaptureRow]: ...
    def finish_capture(
        self,
        capture_id: int,
        ts: datetime,
        status: CaptureStatus,
        *,
        run_id: int | None = None,
        n_snapshots: int | None = None,
        sale_price: int | None = None,
        list_price: int | None = None,
        my_size: str | None = None,
        error: str | None = None,
        raw_ref: str | None = None,
        keep_payload: bool = False,
    ) -> None: ...
    def duplicate_capture(
        self, capture: CaptureRow, sale_price: int, list_price: int, window: timedelta
    ) -> int | None: ...
    def captures(self, *, limit: int = 20, status: str | None = None) -> list[CaptureRow]: ...
    def capture_stats(self, since: datetime) -> CaptureStats: ...
    def last_capture_by_model(self) -> dict[str, datetime]: ...
    def purge_capture_payloads(self, older_than: datetime) -> int: ...
    def close(self) -> None: ...
