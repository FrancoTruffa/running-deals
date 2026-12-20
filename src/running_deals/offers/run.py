"""Orquestación de la Fase 5 en un tick: reglas → antispam → tabla `alerts` → Telegram, y empujones.

El envío real está detrás de `RD_ALERTS_ENABLED=true` (variable de repo de GitHub, como el cron).
Apagado: el tick evalúa y **guarda** las alertas (sent_at NULL), pero no manda nada ni empujones.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import structlog

from running_deals.config import (
    BankPromosConfig,
    EventWindow,
    RulesConfig,
    StoresConfig,
    TrackedConfig,
)
from running_deals.domain import DISPLAY_TZ
from running_deals.notify.telegram import TelegramClient, TelegramError
from running_deals.offers import alerts as alerts_mod
from running_deals.offers import nudges as nudges_mod
from running_deals.offers.engine import evaluate
from running_deals.storage.base import AlertRow, Storage

log = structlog.get_logger()
ENV_FLAG = "RD_ALERTS_ENABLED"


def alerts_enabled() -> bool:
    return os.environ.get(ENV_FLAG, "").strip().lower() == "true"


@dataclass(frozen=True)
class OffersContext:
    tracked: TrackedConfig
    rules: RulesConfig
    promos: BankPromosConfig
    stores: StoresConfig


@dataclass
class OffersResult:
    evaluated: int = 0
    hits: int = 0
    new: int = 0
    closed: int = 0
    kept: int = 0
    suppressed: int = 0
    sent: int = 0
    enabled: bool = False
    messages: list[str] = field(default_factory=list)
    nudge: str | None = None  # "sent" | "pending" (apagado) | None
    errors: list[str] = field(default_factory=list)

    def to_status(self) -> dict[str, object]:
        return {
            "evaluated": self.evaluated,
            "hits": self.hits,
            "new": self.new,
            "closed": self.closed,
            "sent": self.sent,
            "enabled": self.enabled,
            "nudge": self.nudge,
            "errors": len(self.errors),
        }


def _history(storage: Storage, rules: RulesConfig, now: datetime) -> list[AlertRow]:
    recent = storage.alerts(since=now - timedelta(hours=rules.antispam.cooldown_hours + 1))
    open_ = storage.alerts(open_only=True)
    by_id = {a.id: a for a in [*open_, *recent]}
    return list(by_id.values())


def run_offers(
    storage: Storage,
    ctx: OffersContext,
    *,
    now: datetime,
    event: EventWindow | None,
    client: TelegramClient | None,
    enabled: bool,
    dry_run: bool = False,
) -> OffersResult:
    """Evalúa, aplica el antispam y (si no es dry-run) guarda, cierra y manda.

    En dry-run no escribe nada: devuelve los mensajes que saldrían ahora.
    """
    res = OffersResult(enabled=enabled)
    points = storage.rule_points()
    ev = evaluate(points, storage.reference_rows(), tracked=ctx.tracked, rules=ctx.rules, now=now)
    res.evaluated, res.hits = ev.evaluated, len(ev.hits)
    plan = alerts_mod.plan(
        alerts_mod.entries(ev.hits),
        _history(storage, ctx.rules, now),
        fresh_keys=ev.fresh_keys,
        cfg=ctx.rules.antispam,
        now=now,
    )
    res.new, res.closed = len(plan.new), len(plan.close)
    res.kept, res.suppressed = len(plan.kept), len(plan.suppressed)
    today = now.astimezone(DISPLAY_TZ).date()
    # Con el envío activado salen también las abiertas que nunca se mandaron (guardadas con el
    # envío apagado, o un error de Telegram): una vez, después quedan con sent_at.
    unsent = [a for a in plan.kept if a.sent_at is None] if enabled else []
    groups = {g[0].model_name: g for g in alerts_mod.by_model([*plan.new, *unsent])}
    texts = {
        k: alerts_mod.format_group(g, stores=ctx.stores, promos=ctx.promos, today=today)
        for k, g in groups.items()
    }
    res.messages = list(texts.values())

    nudge = nudges_mod.collect(
        points,
        storage.last_capture_by_model(),
        storage.capture_urls(),
        tracked=ctx.tracked,
        rules=ctx.rules,
        event=event,
        event_notified=storage.kv_get(nudges_mod.KV_EVENT),
        now=now,
    )
    nudge_due = nudges_mod.due(
        nudge, last_sent=storage.kv_get(nudges_mod.KV_LAST), event=event, rules=ctx.rules, now=now
    )
    nudge_text = nudges_mod.format_nudge(nudge, ctx.tracked) if nudge_due else None
    if nudge_text:
        res.messages.append(nudge_text)
    if dry_run:
        return res

    storage.close_alerts([a.id for a in plan.close if a.id is not None], now)
    for a in plan.new:
        storage.insert_alert(a)
    if not enabled or client is None:
        res.nudge = "pending" if nudge_text else None
        return res
    for key, group in groups.items():
        try:
            client.send(texts[key])
        except TelegramError as e:
            res.errors.append(f"alerta {key}: {e}")
            continue
        storage.mark_alerts_sent([a.id for a in group if a.id is not None], now)
        res.sent += len(group)
    if nudge_text:
        try:
            client.send(nudge_text)
        except TelegramError as e:
            res.errors.append(f"empujón: {e}")
        else:
            storage.kv_set(nudges_mod.KV_LAST, now.isoformat(), now)
            if nudge.event:
                storage.kv_set(nudges_mod.KV_EVENT, nudge.event, now)
            res.nudge = "sent"
    return res


def preview_messages(
    storage: Storage, ctx: OffersContext, *, now: datetime, code: str | None = None
) -> list[str]:
    """Mensajes [PRUEBA] con las ofertas de ahora, sin antispam y sin escribir en la base."""
    points = storage.rule_points()
    ev = evaluate(points, storage.reference_rows(), tracked=ctx.tracked, rules=ctx.rules, now=now)
    hits = [h for h in ev.hits if code is None or h.code == code.upper()]
    rows = [alerts_mod.to_alert(g, now) for g in alerts_mod.entries(hits)]
    return alerts_mod.messages(
        rows,
        stores=ctx.stores,
        promos=ctx.promos,
        today=now.astimezone(DISPLAY_TZ).date(),
        test=True,
    )
