"""Interfaz de storage (repositorio). Los collectors no la conocen: solo el runner y la CLI.

Pensada para poder cambiar SQLite por Postgres o S3 + Iceberg sin tocar los collectors.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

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
    size_us: str | None
    list_price: int
    sale_price: int
    in_stock: bool
    stock_qty: int | None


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
    def insert_snapshots(self, listing_id: int, run_id: int, snaps: list[PriceSnapshot]) -> int: ...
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
