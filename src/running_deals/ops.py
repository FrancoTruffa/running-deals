"""Avisos operativos de cada tick de la nube (el bot de Telegram queda para ofertas):

- **Alertas por excepción** (cada tick): `health.detect` → un issue por tipo (label `alerta`).
- **Estado diario** (desde la hora del heartbeat, una vez por día): el texto del heartbeat va al
  issue fijo "Estado de running-deals", con el historial de 30 días colapsado; también el issue
  "[revisar] códigos y variantes nuevas". El heartbeat por Telegram queda apagado salvo
  `RD_HEARTBEAT_TELEGRAM=true`.

Sin `GITHUB_TOKEN`/`GITHUB_REPOSITORY` (corridas locales) no toca issues.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import datetime, timedelta

import structlog

from running_deals import health, heartbeat
from running_deals.config import ScheduleConfig, StoresConfig, TrackedConfig
from running_deals.domain import DISPLAY_TZ
from running_deals.money import fmt_ars
from running_deals.notify.github import (
    GitHubError,
    GitHubIssues,
    status_body,
    sync_alerts,
    sync_review,
    sync_status,
)
from running_deals.notify.telegram import TelegramClient, TelegramError
from running_deals.storage.base import Storage

log = structlog.get_logger()

KV_HISTORY = "status_history"  # [{date, text}] de los últimos 30 días
HISTORY_DAYS = 30
REVIEW_WINDOW = timedelta(days=30)


def heartbeat_telegram_enabled() -> bool:
    return os.environ.get("RD_HEARTBEAT_TELEGRAM", "").strip().lower() == "true"


def adidas_without_url(storage: Storage, tracked: TrackedConfig) -> list[str]:
    """Modelos adidas nunca capturados y sin URL conocida (ni `adidas_url` ni una captura)."""
    captured = storage.last_capture_by_model()
    urls = storage.capture_urls()
    return [
        m.name
        for m in tracked.models
        if m.brand == "adidas"
        and m.name not in captured
        and not m.adidas_url
        and m.name not in urls
    ]


def status_text(
    storage: Storage,
    stores: StoresConfig,
    schedule: ScheduleConfig,
    tracked: TrackedConfig,
    now: datetime,
    *,
    automatic: list[str],
) -> str:
    hb = heartbeat.build(storage, stores, schedule, now, automatic=automatic, tracked=tracked)
    text = hb.text
    missing = adidas_without_url(storage, tracked)
    if missing:
        names = ", ".join(n.removeprefix("adidas ").removeprefix("Adizero ") for n in missing)
        text += (
            f"\nadidas nunca capturados y sin URL: {names} (sin empujón: agregá adidas_url en "
            "tracked.yaml o capturá la página una vez)"
        )
    return text


def _review_codes(storage: Storage, tracked: TrackedConfig) -> list[str]:
    """Códigos mapeados "a revisar" (`review_codes`): pendientes, confirmados o desvinculados."""
    unlinked = {u.style_code: u for u in storage.unlinked_codes()}
    captured = storage.captured_codes()
    out = []
    for m in tracked.models:
        for code in m.review_codes:
            u = unlinked.get(code)
            if u is not None:
                state = (
                    f"⚠️ desvinculado el {u.created_at.astimezone(DISPLAY_TZ):%d/%m}: {u.reason}. "
                    f"Sacalo de {m.name} en tracked.yaml (o mapealo al modelo correcto)."
                )
            elif code in captured:
                day = captured[code].astimezone(DISPLAY_TZ)
                state = f"✅ confirmado por la captura del {day:%d/%m}: sacalo de review_codes."
            else:
                state = "pendiente: capturá su página en adidas.com.ar para confirmarlo."
            out.append(f"- `{code}` → {m.name}: {state}")
    return out


def review_body(storage: Storage, now: datetime, tracked: TrackedConfig) -> str | None:
    """Códigos a revisar, sin mapear y variantes nuevas de los últimos 30 días (None: nada)."""
    since = now - REVIEW_WINDOW
    to_review = _review_codes(storage, tracked)
    unmapped = [
        x.listing
        for x in storage.unmapped_since(since)
        if not (x.listing.suggested_new_model or x.listing.unmapped_reason)
    ]
    variants = [v for v in storage.variant_listings() if v.first_seen >= since]
    if not unmapped and not variants and not to_review:
        return None
    out = ["Se actualiza solo una vez por día. Se cierra cuando no queda nada para revisar.", ""]
    if to_review:
        out += ["## Códigos mapeados a revisar (`review_codes`)", "", *to_review, ""]
    if unmapped:
        out += ["## Códigos sin mapear", ""]
        for x in sorted(unmapped, key=lambda x: (x.style_code or "", x.store)):
            sug = f" · sugerido: {x.suggested_model}" if x.suggested_model else ""
            out.append(
                f"- `{x.style_code or 'sin código'}` · {x.store} · {x.title}"
                f" · {x.color_name or 'sin color'}{sug} · [link]({x.url})"
            )
        out += [
            "",
            'Mapear: `uv run running-deals map-code <CÓDIGO> --model "<modelo>"`.',
            "",
        ]
    if variants:
        out += ["## Variantes nuevas (excluidas por `exclude_terms`)", ""]
        for v in sorted(variants, key=lambda v: (v.suggested_new_model, v.style_code or "")):
            price = f" · lista {fmt_ars(v.list_price)}" if v.list_price else ""
            out.append(
                f"- {v.suggested_new_model}: `{v.style_code or 'sin código'}` · {v.store}"
                f" · {v.color_name or 'sin color'}{price}"
            )
        out += ["", 'Sumar: `uv run running-deals add-model "<nombre>" --codes X,Y ...`.']
    return "\n".join(out)


def _history(storage: Storage, today: str, text: str, now: datetime) -> list[dict[str, str]]:
    """Guarda el estado de hoy y devuelve los días anteriores (más nuevo primero)."""
    raw = storage.kv_get(KV_HISTORY)
    items: list[dict[str, str]] = json.loads(raw) if raw else []
    items = [i for i in items if i.get("date") != today]
    previous = sorted(items, key=lambda i: i["date"], reverse=True)[: HISTORY_DAYS - 1]
    keep = [{"date": today, "text": text}, *previous]
    storage.kv_set(KV_HISTORY, json.dumps(keep, ensure_ascii=False), now)
    return previous


def run_ops(
    storage: Storage,
    stores: StoresConfig,
    schedule: ScheduleConfig,
    tracked: TrackedConfig,
    now: datetime,
    *,
    automatic: list[str],
    gh: GitHubIssues | None,
    telegram: TelegramClient | None,
    daily_due: Callable[[datetime, str | None], bool],
    force_daily: bool = False,
) -> str | None:
    """Devuelve "sent" si hizo el estado diario, "error: …" si algo falló, o un resumen corto."""
    errors: list[str] = []
    notes: list[str] = []
    if gh is not None:
        try:
            problems = health.detect(storage, stores, schedule, now, automatic=automatic)
            res = sync_alerts(gh, problems, now)
            if res.opened or res.updated or res.resolved:
                notes.append(f"alertas: {res.summary()}")
        except GitHubError as e:
            errors.append(f"issues de alerta: {e}")

    daily = force_daily or daily_due(now, storage.kv_get(heartbeat.KV_KEY))
    if daily:
        local = now.astimezone(DISPLAY_TZ)
        text = status_text(storage, stores, schedule, tracked, now, automatic=automatic)
        previous = _history(storage, local.date().isoformat(), text, now)
        if gh is not None:
            try:
                body = status_body(f"```text\n{text}\n```", previous)
                notes.append(f"estado: {sync_status(gh, body)}")
                notes.append(f"revisar: {sync_review(gh, review_body(storage, now, tracked))}")
            except GitHubError as e:
                errors.append(f"issue de estado: {e}")
        if telegram is not None:
            try:
                telegram.send(text)
                notes.append("heartbeat por Telegram")
            except TelegramError as e:
                errors.append(f"heartbeat por Telegram: {e}")
        if not errors:  # si el issue falló, el próximo tick lo reintenta
            storage.kv_set(heartbeat.KV_KEY, local.date().isoformat(), now)
    if errors:
        return "error: " + "; ".join(errors)
    if daily:
        log.info("estado diario", notes=notes)
        return "sent"
    return "; ".join(notes) or None
