"""Empujones de captura de adidas: mensajes con links para que **yo** abra la página a mano.

El sistema nunca abre adidas.com.ar: solo manda el link y el motivo. El link sale de
`adidas_url` (tracked.yaml) o, si no está, de la última captura de ese modelo (la URL de la
página capturada queda en la base: se guarda sola).

Sale **solo para modelos con URL y sin captura vigente**:
- nunca se capturó (y el modelo se vende en alguna tienda),
- la captura venció (`manual_capture_ttl_days`),
- en una ventana de evento, no se capturó desde que empezó.
Si además un revendedor lo tiene ≥ 15 % abajo en mi talle, se aclara. Los modelos sin URL no
generan empujón: van al issue de estado diario.

Frecuencia: uno por día como máximo (desde `not_before`, hora local); en ventanas de evento, cada
`event_every_hours`. El inicio de un evento manda uno aunque ya haya salido otro ese día.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal

from running_deals.config import EventWindow, RulesConfig, TrackedConfig
from running_deals.domain import DISPLAY_TZ
from running_deals.money import fmt_ars
from running_deals.offers.engine import OFFICIAL
from running_deals.storage.base import RulePoint

KV_LAST = "nudge_last"  # ISO del último empujón mandado
KV_EVENT = "nudge_event"  # nombre del último evento avisado


@dataclass
class Nudge:
    reasons: dict[str, list[str]] = field(default_factory=dict)  # modelo -> motivos
    urls: dict[str, str] = field(default_factory=dict)  # modelo -> página de adidas.com.ar
    event: str | None = None  # empezó este evento (hay que anotarlo al mandar)

    def __bool__(self) -> bool:
        return bool(self.reasons)


def _short(model: str) -> str:
    return model.removeprefix("adidas ").removeprefix("Adizero ")


def collect(
    points: list[RulePoint],
    last_capture: dict[str, datetime],
    capture_urls: dict[str, str],
    *,
    tracked: TrackedConfig,
    rules: RulesConfig,
    event: EventWindow | None,
    event_notified: str | None,
    now: datetime,
) -> Nudge:
    """Motivos de empujón por modelo adidas con URL (sin mirar la frecuencia)."""
    mine = tracked.user.sizes_for("adidas")
    ttl = timedelta(days=tracked.user.manual_capture_ttl_days)
    stale_seen = now - timedelta(hours=rules.stale_hours)
    event_start = (
        datetime.combine(event.start, time(0), tzinfo=DISPLAY_TZ) if event is not None else None
    )

    last: dict[tuple[int, str], RulePoint] = {}
    for p in points:
        last[(p.listing_id, p.size_raw)] = p
    on_sale: set[str] = set()
    drops: dict[str, list[str]] = defaultdict(list)
    for p in last.values():
        if p.brand != "adidas" or p.last_seen < stale_seen or p.store_kind == OFFICIAL:
            continue
        on_sale.add(p.model_name)
        if (
            p.in_stock
            and p.size_us is not None
            and Decimal(p.size_us) in mine
            and p.sale_price <= p.list_price * (1 - rules.nudges.reseller_drop)
        ):
            pct = 100 * (1 - p.sale_price / p.list_price)
            drops[p.model_name].append(f"{p.store} {fmt_ars(p.sale_price)} (-{pct:.0f}%)")

    out = Nudge()
    if event is not None and event_notified != event.name:
        out.event = event.name
    for m in tracked.models:
        if m.brand != "adidas":
            continue
        url = m.adidas_url or capture_urls.get(m.name)
        if not url:
            continue  # sin URL: va al issue de estado, no a Telegram
        captured = last_capture.get(m.name)
        if captured is None:
            if m.name not in on_sale:
                continue
            reasons = ["nunca se capturó"]
        elif now - captured > ttl:
            reasons = [f"captura vencida (hace {(now - captured).days} d)"]
        elif event_start is not None and captured < event_start:
            reasons = [f"no se capturó desde que empezó {event.name if event else ''}".strip()]
        else:
            continue
        if drops.get(m.name):
            reasons.append("baja en revendedor: " + ", ".join(sorted(set(drops[m.name]))))
        out.reasons[m.name] = reasons
        out.urls[m.name] = url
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
    head = "📸 Empujón: capturá adidas.com.ar (abrilo vos; el sistema no entra)"
    if nudge.event:
        head += f" · {nudge.event}"
    lines = [("[PRUEBA] " if test else "") + head]
    for model, reasons in nudge.reasons.items():
        lines.append("")
        lines.append(f"• {_short(model)}: {'; '.join(reasons)}")
        lines.append(f"  {nudge.urls[model]}")
    return "\n".join(lines)
