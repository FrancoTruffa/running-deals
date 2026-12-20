"""Tipos del dominio: listings, snapshots, corridas. Sin lógica de negocio."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

DISPLAY_TZ = ZoneInfo("America/Argentina/Cordoba")  # la base guarda UTC


class SizeSystem(StrEnum):
    AR = "AR"
    US = "US"
    UK = "UK"
    EU = "EU"
    CM = "CM"


class RunStatus(StrEnum):
    OK = "ok"
    PARTIAL = "partial"
    BLOCKED = "blocked"
    ERROR = "error"
    ABANDONED = "abandoned"  # quedó sin terminar (proceso muerto, Mac dormida): se marca después
    SKIPPED = "skipped"  # no se corrió por min_interval_hours (no se guarda en runs)


class StoreKind(StrEnum):
    OFFICIAL_BRAND = "official_brand"
    RESELLER = "reseller"
    MARKETPLACE_OFFICIAL_STORE = "marketplace_official_store"


# size_raw de un precio sin talle: captura sin talles visibles u otro color visto en otra página.
NO_SIZE_RAW = "*"


class ListingStatus(StrEnum):
    MAPPED = "mapped"
    UNMAPPED = "unmapped"


@dataclass(frozen=True)
class SizeInfo:
    size_raw: str
    size_system: SizeSystem
    size_us: Decimal | None  # talle US de hombre; None si no hay certeza
    issue: str | None = None  # formato no comparable (se reporta; no se guarda)


@dataclass(frozen=True)
class Listing:
    store: str
    store_product_id: str
    url: str
    title: str
    style_code: str | None
    brand: str | None
    model_name: str | None  # modelo trackeado si el código está mapeado
    status: ListingStatus
    suggested_model: str | None = None  # para unmapped: modelo cuya búsqueda lo trajo
    color_name: str | None = None  # color publicado por la tienda (cada color tiene su código)
    # Variante de un modelo trackeado que quedó afuera por `exclude_terms` (ej. "... Evo SL Woven"):
    # no se crea el modelo solo; se lista en el heartbeat y se suma con `add-model`.
    suggested_new_model: str | None = None
    unmapped_reason: str | None = None  # por qué un código de tracked.yaml no está vinculado


@dataclass(frozen=True)
class PriceSnapshot:
    store: str
    store_product_id: str
    ts: datetime  # UTC
    size: SizeInfo
    list_price: int  # centavos ARS
    sale_price: int  # centavos ARS
    currency: str
    in_stock: bool
    stock_qty: int | None
    seller_id: str | None
    promo_tags: dict[str, Any] = field(default_factory=dict)
    raw_ref: str | None = None


@dataclass
class CollectorReport:
    """Novedades de una corrida para mostrar al usuario (no son errores)."""

    unmapped: list[Listing] = field(default_factory=list)
    seller_conflicts: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    size_issues: list[str] = field(default_factory=list)  # talles no comparables -> NULL

    def merge(self, other: CollectorReport) -> None:
        self.unmapped.extend(other.unmapped)
        self.seller_conflicts.extend(other.seller_conflicts)
        self.skipped.extend(other.skipped)
        self.notes.extend(other.notes)
        self.size_issues.extend(other.size_issues)

    def add_size_issue(self, issue: str) -> None:
        if issue not in self.size_issues:
            self.size_issues.append(issue)


def fmt_size(value: Decimal | None) -> str | None:
    """Formato canónico de talle: '10', '10.5'."""
    if value is None:
        return None
    if value == value.to_integral_value():
        return str(int(value))
    return f"{value.normalize():f}"
