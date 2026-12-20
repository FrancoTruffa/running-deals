"""Reglas de ofertas: de los snapshots a "hits" (listing + mi talle que cumple al menos una regla).

Se evalúa el último precio de cada listing + talle, **solo en mis talles objetivo con stock**
(`target_sizes` de tracked.yaml). Las reglas (umbrales en `config/rules.yaml`):

- `cold_start`: menos de 21 días de historia, descuento ≥ 30 % sobre la lista, y esa lista
  coincide (±5 %) con la referencia oficial o con otra tienda para el mismo código. En una tienda
  oficial (nike.com.ar, adidas.com.ar) la lista es la referencia.
- `historical_min`: el precio es un mínimo nuevo (estricto) de 90 días, con ≥ 21 días de cobertura.
- `median`: ≥ 20 % abajo de la mediana de 60 días **ponderada por tiempo** (los snapshots solo se
  guardan con cambios: cada precio pesa lo que duró), con ≥ 14 días de cobertura.
- `official`: revendedor ≥ 20 % abajo de la referencia oficial vigente (`reference_prices`).
- `color`: ≥ 15 % abajo de la mediana de lista de los otros colores del modelo (misma tienda o
  tiendas oficiales).

Flags informativos (no disparan solos): `inflated` (la lista subió en los 14 días previos al
descuento) y `generation` (el modelo baja desde que apareció su sucesor).
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from running_deals.collectors.common import norm_text
from running_deals.config import RulesConfig, TrackedConfig, TrackedModel
from running_deals.storage.base import ReferenceRow, RulePoint

RULE_LABELS = {
    "cold_start": "arranque en frío",
    "historical_min": "mínimo de 90 días",
    "median": "contra la mediana de 60 días",
    "official": "contra el oficial",
    "color": "descuento por color",
}
OFFICIAL = "official_brand"
NIKE_REF_MAX_AGE_DAYS = 7  # la lista de nike.com.ar como referencia (Nike corre cada ~6 h)


@dataclass
class Hit:
    """Un listing + talle mío con stock que cumple al menos una regla."""

    model: str
    brand: str
    size_us: str
    size_raw: str
    store: str
    store_kind: str
    url: str
    code: str
    color: str | None
    sale: int
    list_price: int
    since: datetime  # desde cuándo está a este precio
    since_first: bool  # ese "desde" es el primer dato que tenemos (puede venir de antes)
    history_days: float
    first_ts: datetime | None = None  # primer snapshot de este listing + talle
    prev_min: int | None = None  # mínimo de 90 días antes del precio actual
    rules: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    reference: ReferenceRow | None = None
    min_90: int | None = None
    median_60: int | None = None
    colors_list: int | None = None  # mediana de lista de los otros colores

    @property
    def discount(self) -> float:
        return 1 - self.sale / self.list_price if self.list_price else 0.0

    @property
    def akey(self) -> str:
        return f"{self.model}|{self.size_us}|{self.code}"


@dataclass
class Evaluation:
    hits: list[Hit] = field(default_factory=list)
    # claves (modelo|talle|código) de mis talles vistos hace poco, cumplan o no: una alerta
    # abierta se cierra solo si su clave está acá y ya no es hit (no por falta de datos)
    fresh_keys: set[str] = field(default_factory=set)
    excluded: list[str] = field(default_factory=list)  # por exclude_colors
    evaluated: int = 0


def time_weighted_median(points: list[RulePoint], start: datetime, end: datetime) -> int | None:
    """Mediana del precio de venta entre `start` y `end`, ponderando cada precio por cuánto
    tiempo estuvo vigente (un snapshot vale hasta el siguiente)."""
    weights: dict[int, float] = defaultdict(float)
    pts = [p for p in points if p.ts <= end]
    for i, p in enumerate(pts):
        a = max(p.ts, start)
        b = min(pts[i + 1].ts if i + 1 < len(pts) else end, end)
        if b > a:
            weights[p.sale_price] += (b - a).total_seconds()
    total = sum(weights.values())
    if total <= 0:
        return None
    acc = 0.0
    for price in sorted(weights):
        acc += weights[price]
        if acc >= total / 2:
            return price
    return None  # pragma: no cover


def price_since(series: list[RulePoint]) -> datetime:
    """Desde cuándo rige el precio de venta actual (los snapshots de stock no lo cortan)."""
    cur = series[-1].sale_price
    since = series[-1].ts
    for p in reversed(series):
        if p.sale_price != cur:
            break
        since = p.ts
    return since


def color_excluded(model: TrackedModel, code: str, color: str | None) -> bool:
    for x in model.exclude_colors:
        if x.strip().upper() == code or (color and norm_text(x) in norm_text(color)):
            return True
    return False


def _within(a: int, b: int, tol: float) -> bool:
    return abs(a - b) <= tol * b


def _reference_valid(ref: ReferenceRow, ttl_days: int) -> bool:
    if ref.source == "manual_capture":
        return ref.age_days <= ttl_days
    return ref.age_days <= NIKE_REF_MAX_AGE_DAYS


def evaluate(
    points: list[RulePoint],
    references: list[ReferenceRow],
    *,
    tracked: TrackedConfig,
    rules: RulesConfig,
    now: datetime,
) -> Evaluation:
    out = Evaluation()
    series: dict[tuple[int, str], list[RulePoint]] = defaultdict(list)
    by_listing: dict[int, RulePoint] = {}
    first_by_model: dict[str, datetime] = {}
    for p in points:  # vienen ordenados por ts
        series[(p.listing_id, p.size_raw)].append(p)
        by_listing[p.listing_id] = p
        first_by_model.setdefault(p.model_name, p.ts)
    refs = {r.style_code: r for r in references}
    models = {m.name: m for m in tracked.models}
    successor = {m.successor_of: m.name for m in tracked.models if m.successor_of}
    ttl = tracked.user.manual_capture_ttl_days
    stale = now - timedelta(hours=rules.stale_hours)

    # lista vigente por código y tienda (para validar la lista del arranque en frío)
    list_by_code: dict[str, dict[str, int]] = defaultdict(dict)
    for last in by_listing.values():
        if last.style_code and last.last_seen >= stale:
            list_by_code[last.style_code][last.store] = last.list_price

    for (_, _), pts in series.items():
        cur = pts[-1]
        mine = tracked.user.sizes_for(cur.brand)
        if cur.size_us is None or Decimal(cur.size_us) not in mine or not cur.style_code:
            continue
        if cur.last_seen < stale:
            continue
        hit = Hit(
            model=cur.model_name,
            brand=cur.brand,
            size_us=cur.size_us,
            size_raw=cur.size_raw,
            store=cur.store,
            store_kind=cur.store_kind,
            url=cur.url,
            code=cur.style_code,
            color=cur.color_name,
            sale=cur.sale_price,
            list_price=cur.list_price,
            since=price_since(pts),
            since_first=price_since(pts) == pts[0].ts,
            history_days=(now - pts[0].ts).total_seconds() / 86400,
            first_ts=pts[0].ts,
        )
        out.fresh_keys.add(hit.akey)
        if not cur.in_stock:
            continue
        out.evaluated += 1
        _apply_rules(hit, pts, by_listing, list_by_code, refs, successor, first_by_model,
                     rules=rules, ttl=ttl, now=now, stale=stale)  # fmt: skip
        if not hit.rules:
            continue
        model = models.get(hit.model)
        if model is not None and color_excluded(model, hit.code, hit.color):
            out.excluded.append(f"{hit.code} {hit.color or ''} ({hit.store}): exclude_colors")
            continue
        out.hits.append(hit)
    return out


def _apply_rules(
    hit: Hit,
    pts: list[RulePoint],
    by_listing: dict[int, RulePoint],
    list_by_code: dict[str, dict[str, int]],
    refs: dict[str, ReferenceRow],
    successor: dict[str, str],
    first_by_model: dict[str, datetime],
    *,
    rules: RulesConfig,
    ttl: int,
    now: datetime,
    stale: datetime,
) -> None:
    cur = pts[-1]
    coverage = hit.history_days
    ref = refs.get(hit.code)
    if ref is not None and _reference_valid(ref, ttl):
        hit.reference = ref

    # arranque en frío
    cs = rules.cold_start
    if coverage < cs.max_history_days and hit.discount >= cs.min_discount:
        others = [lp for st, lp in list_by_code[hit.code].items() if st != hit.store]
        valid = (
            hit.store_kind == OFFICIAL
            or any(_within(hit.list_price, lp, cs.list_tolerance) for lp in others)
            or (
                hit.reference is not None
                and _within(hit.list_price, hit.reference.reference_price, cs.list_tolerance)
            )
        )
        if valid:
            hit.rules.append("cold_start")

    # mínimo de 90 días (nuevo mínimo, estricto)
    hm = rules.historical_min
    window = [p for p in pts if now - timedelta(days=hm.window_days) <= p.ts]
    hit.min_90 = min(p.sale_price for p in window) if window else cur.sale_price
    prior = [p.sale_price for p in window if p.ts < hit.since]
    hit.prev_min = min(prior) if prior else None
    if coverage >= hm.min_coverage_days and prior and hit.sale < min(prior):
        hit.rules.append("historical_min")

    # mediana ponderada por tiempo
    md = rules.median
    hit.median_60 = time_weighted_median(pts, now - timedelta(days=md.window_days), now)
    if (
        coverage >= md.min_coverage_days
        and hit.median_60
        and hit.sale <= hit.median_60 * (1 - md.min_discount)
    ):
        hit.rules.append("median")

    # contra el oficial (solo revendedores)
    if (
        hit.store_kind != OFFICIAL
        and hit.reference is not None
        and hit.sale <= hit.reference.reference_price * (1 - rules.official.min_discount)
    ):
        hit.rules.append("official")

    # descuento por color: otros códigos del mismo modelo, en esta tienda o en las oficiales
    lists = [
        last.list_price
        for last in by_listing.values()
        if last.model_name == hit.model
        and last.style_code != hit.code
        and last.last_seen >= stale
        and (last.store == hit.store or last.store_kind == OFFICIAL)
    ]
    if lists:
        hit.colors_list = int(statistics.median(lists))
        if hit.sale <= hit.colors_list * (1 - rules.color.min_discount):
            hit.rules.append("color")

    # flags
    lookback = hit.since - timedelta(days=rules.flags.inflated_lookback_days)
    if any(lookback <= p.ts < hit.since and p.list_price < cur.list_price for p in pts):
        hit.flags.append("inflated")
    succ = successor.get(hit.model)
    if succ and succ in first_by_model:
        before = [p for p in pts if p.ts <= first_by_model[succ]]
        if before and hit.sale < before[-1].sale_price:
            hit.flags.append(f"generation:{succ}")
