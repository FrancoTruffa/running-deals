"""Empujones de captura de adidas: mensajes con links para que **yo** abra la página a mano.

El sistema nunca abre adidas.com.ar: solo manda el link (`adidas_url` de tracked.yaml) y el motivo.
Un modelo sin `adidas_url` sale igual, con "sin URL, agregala en tracked.yaml".

Motivos (v2):
- `event`: empezó una ventana de evento (todos los modelos adidas que se venden en alguna tienda);
- `reseller_drop`: un revendedor tiene un modelo adidas ≥ 15 % abajo de su lista, en mi talle con
  stock, y la captura del modelo no es de hoy;
- `stale`: la captura del modelo venció (`manual_capture_ttl_days`) o nunca se capturó, y el modelo
  se vende en alguna tienda.

Frecuencia: uno por día como máximo (desde `not_before`, hora local); en ventanas de evento, cada
`event_every_hours`. El inicio de un evento manda uno aunque ya haya salido otro ese día.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from running_deals.config import EventWindow, RulesConfig, TrackedConfig
from running_deals.domain import DISPLAY_TZ
from running_deals.money import fmt_ars
from running_deals.offers.engine import OFFICIAL
from running_deals.storage.base import RulePoint

KV_LAST = "nudge_last"  # ISO del último empujón mandado
KV_EVENT = "nudge_event"  # nombre del último evento avisado
NO_URL = "sin URL, agregala en tracked.yaml (adidas_url)"


@dataclass
class Nudge:
    reasons: dict[str, list[str]] = field(default_factory=dict)  # modelo -> motivos
    event: str | None = None  # empezó este evento (hay que anotarlo al mandar)

    def __bool__(self) -> bool:
        return bool(self.reasons)


def _short(model: str) -> str:
    return model.removeprefix("adidas ").removeprefix("Adizero ")


def collect(
    points: list[RulePoint],
    last_capture: dict[str, datetime],
    *,
    tracked: TrackedConfig,
    rules: RulesConfig,
    event: EventWindow | None,
    event_notified: str | None,
    now: datetime,
) -> Nudge:
    """Motivos de empujón por modelo adidas (sin mirar la frecuencia)."""
    adidas = [m for m in tracked.models if m.brand == "adidas"]
    mine = tracked.user.sizes_for("adidas")
    ttl = timedelta(days=tracked.user.manual_capture_ttl_days)
    today = now.astimezone(DISPLAY_TZ).date()
    stale_seen = now - timedelta(hours=rules.stale_hours)

    last: dict[tuple[int, str], RulePoint] = {}
    for p in points:
        last[(p.listing_id, p.size_raw)] = p
    on_sale: set[str] = set()
    drops: dict[str, list[str]] = defaultdict(list)
    for p in last.values():
        if p.brand != "adidas" or p.last_seen < stale_seen:
            continue
        if p.store_kind != OFFICIAL:
            on_sale.add(p.model_name)
        if (
            p.store_kind != OFFICIAL
            and p.in_stock
            and p.size_us is not None
            and Decimal(p.size_us) in mine
            and p.sale_price <= p.list_price * (1 - rules.nudges.reseller_drop)
        ):
            pct = 100 * (1 - p.sale_price / p.list_price)
            drops[p.model_name].append(f"{p.store} {fmt_ars(p.sale_price)} (-{pct:.0f} %)")

    out = Nudge()
    if event is not None and event_notified != event.name:
        out.event = event.name
    for m in adidas:
        reasons: list[str] = []
        captured = last_capture.get(m.name)
        if out.event and (m.name in on_sale or captured):
            reasons.append(f"empezó {event.name if event else ''}".strip())
        captured_today = captured is not None and captured.astimezone(DISPLAY_TZ).date() == today
        if drops.get(m.name) and not captured_today:
            reasons.append("baja en revendedor: " + ", ".join(sorted(set(drops[m.name]))))
        if m.name in on_sale:
            if captured is None:
                reasons.append("nunca se capturó")
            elif now - captured > ttl:
                days = (now - captured).days
                reasons.append(f"captura vencida (hace {days} d)")
        if reasons:
            out.reasons[m.name] = reasons
    return out


def due(
    nudge: Nudge,
    *,
    last_sent: str | None,
    event: EventWindow | None,
    rules: RulesConfig,
    now: datetime,
) -> bool:
    """¿Toca mandarlo ahora? (frecuencia y horario)."""
    if not nudge:
        return False
    local = now.astimezone(DISPLAY_TZ)
    if local.time() < rules.nudges.not_before:
        return False
    if nudge.event:
        return True
    if last_sent is None:
        return True
    prev = datetime.fromisoformat(last_sent)
    if event is not None:
        return now - prev >= timedelta(hours=rules.nudges.event_every_hours)
    return prev.astimezone(DISPLAY_TZ).date() < local.date()


def format_nudge(nudge: Nudge, tracked: TrackedConfig, *, test: bool = False) -> str:
    urls = {m.name: m.adidas_url for m in tracked.models}
    head = "📸 Empujón: capturá adidas.com.ar (abrilo vos; el sistema no entra)"
    if nudge.event:
        head += f" · {nudge.event}"
    lines = [("[PRUEBA] " if test else "") + head]
    for model, reasons in nudge.reasons.items():
        lines.append("")
        lines.append(f"• {_short(model)}: {'; '.join(reasons)}")
        lines.append(f"  {urls.get(model) or NO_URL}")
    return "\n".join(lines)
