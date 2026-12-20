"""Carga y validación de la configuración YAML (pydantic v2)."""

from __future__ import annotations

from datetime import date, time
from decimal import Decimal
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from running_deals.codes import normalize_code
from running_deals.domain import SizeSystem, StoreKind

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"

Brand = Literal["nike", "adidas"]
Where = Literal["cloud", "local"]  # cloud = GitHub Actions; local = la Mac


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------------- tracked.yaml ----------------


class ReferenceFit(_Strict):
    brand: Brand
    model: str
    labels: dict[str, str]


class BrandTarget(_Strict):
    """Talles objetivo de una marca.

    match="us": se compara `size_us` (Nike: US directo o derivado con tablas oficiales).
    match="label": se compara la etiqueta de la marca tal como la publica la tienda, en su
    propio sistema (adidas: AR 43 / UK 10 / US 10.5). Sin tablas de conversión.
    """

    match: Literal["us", "label"] = "us"
    us: list[str] = Field(default_factory=list)
    ar: list[str] = Field(default_factory=list)
    uk: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _label_needs_single_us(self) -> BrandTarget:
        if self.match == "label" and len(self.us) != 1:
            raise ValueError("match=label requiere exactamente un talle US (el de la etiqueta)")
        return self

    def labels_for(self, system: str) -> list[str]:
        return {"AR": self.ar, "UK": self.uk, "US": self.us}.get(system, [])


class UserConfig(_Strict):
    reference_fit: ReferenceFit
    target_sizes: dict[Brand, BrandTarget]
    nike_confirmed: bool = False
    extra_half_sizes: bool = False
    # la captura manual de adidas vale como referencia oficial durante estos días
    manual_capture_ttl_days: int = Field(default=7, ge=1)

    def sizes_for(self, brand: str, *, include_unconfirmed: bool = False) -> set[Decimal]:
        """Talles US objetivo de una marca. Los de Nike solo si están confirmados."""
        if brand == "nike" and not (self.nike_confirmed or include_unconfirmed):
            return set()
        target = self.target_sizes.get(brand)  # type: ignore[call-overload]
        base = {Decimal(s) for s in target.us} if target else set()
        if self.extra_half_sizes:
            half = Decimal("0.5")
            base |= {s + half for s in base} | {s - half for s in base}
        return base


class TrackedModel(_Strict):
    name: str
    brand: Brand
    search_terms: list[str]
    style_codes: list[str] = Field(default_factory=list)
    include_variants: list[str] = Field(default_factory=list)
    exclude_terms: list[str] = Field(default_factory=list)
    successor_of: str | None = None
    # colores que no quiero en alertas: código ("JP6623") o texto del nombre del color ("rosa")
    exclude_colors: list[str] = Field(default_factory=list)
    # página de adidas.com.ar del modelo, para los empujones de captura (solo adidas)
    adidas_url: str | None = Field(default=None, pattern=r"^https://www\.adidas\.com\.ar/")
    # códigos mapeados "a revisar" (solo adidas): si una captura de su página propia dice otro
    # modelo, se desvinculan y se avisa en el issue [revisar]. Tienen que estar en style_codes.
    review_codes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _review_codes_tracked(self) -> TrackedModel:
        missing = set(self.review_codes) - set(self.style_codes)
        if missing:
            raise ValueError(f"{self.name}: review_codes fuera de style_codes: {sorted(missing)}")
        return self

    @field_validator("style_codes", "review_codes")
    @classmethod
    def _canonical_codes(cls, v: list[str]) -> list[str]:
        out = []
        for raw in v:
            code = normalize_code(raw)
            if code is None:
                raise ValueError(f"código con formato desconocido: {raw!r}")
            out.append(code)
        return out


class TrackedConfig(_Strict):
    user: UserConfig
    models: list[TrackedModel]

    def model_by_code(self) -> dict[str, TrackedModel]:
        index: dict[str, TrackedModel] = {}
        for m in self.models:
            for code in m.style_codes:
                if code in index:
                    raise ValueError(f"{code} está en dos modelos: {index[code].name} y {m.name}")
                index[code] = m
        return index

    def model_named(self, name: str) -> TrackedModel:
        for m in self.models:
            if m.name.lower() == name.lower():
                return m
        raise KeyError(f"modelo no encontrado: {name!r}")


# ---------------- stores.yaml ----------------


class VtexOptions(_Strict):
    size_field: str
    size_system: SizeSystem
    refid_size_heuristic: bool = False


class SfccOptions(_Strict):
    """Grupo Dabra (SFCC). El HTML es idéntico en dexter/moov/stockcenter (docs/discovery.md):
    acá solo va lo que podría cambiar por tienda."""

    search_path: str = "/buscar"
    no_results_marker: str = "No encontramos resultados para la palabra que ingresaste."
    size_system: SizeSystem = SizeSystem.AR  # data-attr-value de li.variation-attribute-size


def _local_only() -> list[Where]:
    return ["local"]


class ManualOptions(_Strict):
    """Captura asistida (adidas_manual): sistema de las etiquetas de talle sin prefijo."""

    size_system: SizeSystem = SizeSystem.AR


class StoreConfig(_Strict):
    name: str
    platform: Literal["vtex", "sfcc", "manual"]
    kind: StoreKind
    base_url: str
    transport: Literal["httpx", "playwright", "none"]
    brands: list[Brand]
    headless: bool = True
    enabled: bool = True
    # Intervalo mínimo entre corridas de esta tienda (fuera de ventanas de evento).
    # Durante una ventana de evento manda el intervalo de evento del scheduler (Fase 6).
    min_interval_hours: float | None = Field(default=None, gt=0)
    # Tope duro de una corrida: al vencer se cancela (cierra el navegador) y queda `error`.
    max_run_minutes: float | None = Field(default=None, gt=0)
    # Dónde puede correr: "cloud" (GitHub Actions) y/o "local" (la Mac). Por defecto solo local.
    runs_in: list[Where] = Field(default_factory=_local_only, min_length=1)
    vtex: VtexOptions | None = None
    sfcc: SfccOptions | None = None
    manual: ManualOptions | None = None

    @model_validator(mode="after")
    def _platform_options(self) -> StoreConfig:
        if self.platform == "vtex" and self.vtex is None:
            raise ValueError(f"{self.name}: platform vtex requiere el bloque vtex")
        if self.platform == "sfcc" and self.sfcc is None:
            raise ValueError(f"{self.name}: platform sfcc requiere el bloque sfcc")
        return self


class StoreDefaults(_Strict):
    min_interval_s: float = 4.0
    jitter_s: float = 3.0
    timeout_s: float = 30.0
    max_retries: int = 2
    max_pages: int = 3


class StoresConfig(_Strict):
    defaults: StoreDefaults
    stores: dict[str, StoreConfig]


# ---------------- size_charts.yaml ----------------


class ChartRow(_Strict):
    us: str
    ar: list[str] = Field(default_factory=list)
    uk: str | None = None
    eu: str | None = None
    foot_length_cm: str | None = None


class SizeChart(_Strict):
    brand: Brand
    official: bool
    source: str
    retrieved: str
    note: str = ""
    rows: list[ChartRow]


class HeuristicFlag(_Strict):
    enabled: bool
    validated_against: str | None = None
    reason: str | None = None


class SizeChartsConfig(_Strict):
    charts: dict[str, SizeChart]
    newsport_refid_heuristic: dict[Brand, HeuristicFlag]


# ---------------- carga ----------------


def _load_yaml(path: Path) -> object:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


# ---------------- schedule.yaml ----------------


class EventWindow(_Strict):
    name: str
    start: date
    end: date

    @model_validator(mode="after")
    def _order(self) -> EventWindow:
        if self.end < self.start:
            raise ValueError(f"evento {self.name}: end antes que start")
        return self


class HeartbeatConfig(_Strict):
    at: time = time(21, 0)
    db_limit_mb: int = Field(default=500, gt=0)
    db_warn_pct: int = Field(default=80, gt=0, le=100)


class OpsConfig(_Strict):
    # Vencimiento del token fine-grained de GitHub que usa el disparador del tick (pg_cron →
    # workflow_dispatch, ops/supabase/tick_trigger.sql). El heartbeat avisa 14 días antes.
    github_token_expires: date | None = None


class ScheduleConfig(_Strict):
    timezone: str = "America/Argentina/Cordoba"
    normal_interval_hours: float = Field(default=3, gt=0)
    event_interval_minutes: float = Field(default=45, gt=0)
    event_extra_checks: list[time] = Field(default_factory=list)
    due_tolerance_minutes: float = Field(default=10, ge=0)
    events: list[EventWindow] = Field(default_factory=list)
    heartbeat: HeartbeatConfig = Field(default_factory=HeartbeatConfig)
    ops: OpsConfig = Field(default_factory=OpsConfig)


def load_schedule(path: Path | None = None) -> ScheduleConfig:
    return ScheduleConfig.model_validate(_load_yaml(path or CONFIG_DIR / "schedule.yaml") or {})


def load_tracked(path: Path | None = None) -> TrackedConfig:
    return TrackedConfig.model_validate(_load_yaml(path or CONFIG_DIR / "tracked.yaml"))


def load_stores(path: Path | None = None) -> StoresConfig:
    return StoresConfig.model_validate(_load_yaml(path or CONFIG_DIR / "stores.yaml"))


def load_size_charts(path: Path | None = None) -> SizeChartsConfig:
    return SizeChartsConfig.model_validate(_load_yaml(path or CONFIG_DIR / "size_charts.yaml"))


# ---------------- rules.yaml (Fase 5) ----------------


class ColdStartRule(_Strict):
    max_history_days: int = Field(default=21, ge=1)
    min_discount: float = Field(default=0.30, gt=0, lt=1)
    list_tolerance: float = Field(default=0.05, ge=0, lt=1)


class HistoricalMinRule(_Strict):
    window_days: int = Field(default=90, ge=1)
    min_coverage_days: int = Field(default=21, ge=0)


class MedianRule(_Strict):
    window_days: int = Field(default=60, ge=1)
    min_coverage_days: int = Field(default=14, ge=0)
    min_discount: float = Field(default=0.20, gt=0, lt=1)


class DiscountRule(_Strict):
    min_discount: float = Field(gt=0, lt=1)


class FlagsConfig(_Strict):
    inflated_lookback_days: int = Field(default=14, ge=1)


class AntispamConfig(_Strict):
    min_drop: float = Field(default=0.03, ge=0, lt=1)
    cooldown_hours: float = Field(default=72, ge=0)


class NudgesConfig(_Strict):
    reseller_drop: float = Field(default=0.15, gt=0, lt=1)
    event_every_hours: float = Field(default=6, gt=0)
    not_before: time = time(9, 0)  # hora local: ningún empujón de madrugada


class RulesConfig(_Strict):
    cold_start: ColdStartRule = Field(default_factory=ColdStartRule)
    historical_min: HistoricalMinRule = Field(default_factory=HistoricalMinRule)
    median: MedianRule = Field(default_factory=MedianRule)
    official: DiscountRule = Field(default_factory=lambda: DiscountRule(min_discount=0.20))
    color: DiscountRule = Field(default_factory=lambda: DiscountRule(min_discount=0.15))
    flags: FlagsConfig = Field(default_factory=FlagsConfig)
    stale_hours: float = Field(default=36, gt=0)
    antispam: AntispamConfig = Field(default_factory=AntispamConfig)
    nudges: NudgesConfig = Field(default_factory=NudgesConfig)


def load_rules(path: Path | None = None) -> RulesConfig:
    return RulesConfig.model_validate(_load_yaml(path or CONFIG_DIR / "rules.yaml") or {})


# ---------------- bank_promos.yaml (Fase 5) ----------------

Weekday = Literal["lun", "mar", "mie", "jue", "vie", "sab", "dom"]
WEEKDAYS: tuple[str, ...] = ("lun", "mar", "mie", "jue", "vie", "sab", "dom")


class Card(_Strict):
    bank: str
    card: str = "*"


class BankPromo(_Strict):
    store: str
    bank: str
    card: str = "*"
    days: list[Weekday] = Field(default_factory=list)
    pct: float = Field(gt=0, lt=1)
    cap: int | None = Field(default=None, gt=0)  # tope de reintegro en pesos
    installments: int | None = Field(default=None, ge=1)
    valid_from: date
    valid_to: date

    @model_validator(mode="after")
    def _order(self) -> BankPromo:
        if self.valid_to < self.valid_from:
            raise ValueError(f"promo {self.bank} en {self.store}: valid_to antes de valid_from")
        return self


class BankPromosConfig(_Strict):
    my_cards: list[Card] = Field(default_factory=list)
    promos: list[BankPromo] = Field(default_factory=list)


def load_bank_promos(path: Path | None = None) -> BankPromosConfig:
    return BankPromosConfig.model_validate(
        _load_yaml(path or CONFIG_DIR / "bank_promos.yaml") or {}
    )
