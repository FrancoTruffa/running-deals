"""Heartbeat diario por Telegram: si no llega, algo se cayó (cron, Actions, Supabase o la Mac).

Resume las últimas 24 h por tienda (ok/partial/blocked/error), la última corrida ok, códigos sin
mapear nuevos, snapshots nuevos y el tamaño de la base contra el límite del plan Free.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

from running_deals.config import ScheduleConfig, StoresConfig
from running_deals.domain import DISPLAY_TZ
from running_deals.notify.telegram import TelegramClient
from running_deals.storage.base import Storage

KV_KEY = "heartbeat_last_sent"
WINDOW = timedelta(hours=24)
LOCAL_STALE = timedelta(hours=24)  # una tienda solo local sin correr en 24 h: ¿Mac apagada?
STATUSES = ("ok", "partial", "blocked", "error")


@dataclass(frozen=True)
class Heartbeat:
    text: str
    warnings: int


def _ago(now: datetime, ts: datetime | None) -> str:
    if ts is None:
        return "nunca"
    h = (now - ts).total_seconds() / 3600
    return f"hace {h:.0f} h" if h >= 1.5 else f"hace {max(1, round(h * 60))} min"


def build(
    storage: Storage,
    stores: StoresConfig,
    schedule: ScheduleConfig,
    now: datetime,
    *,
    automatic: list[str],
) -> Heartbeat:
    since = now - WINDOW
    runs = storage.runs_since(since)
    warnings = 0
    local = now.astimezone(DISPLAY_TZ)
    lines = [f"running-deals · resumen {local:%d/%m %H:%M}", ""]

    for key in automatic:
        cfg = stores.stores[key]
        mine = [r for r in runs if r.store == key]
        counts = Counter(r.status or "sin terminar" for r in mine)
        last_ok = storage.last_ok_run(key)
        parts = [f"{counts[s]} {s}" for s in STATUSES if counts[s]]
        if counts["sin terminar"]:
            parts.append(f"{counts['sin terminar']} sin terminar")
        bad = counts["blocked"] + counts["error"]
        flag = ""
        if not mine:
            if "cloud" in cfg.runs_in:
                flag = " ⚠️ sin corridas"
            elif last_ok is None or now - last_ok > LOCAL_STALE:
                flag = " ⚠️ sin correr (¿Mac apagada?)"
        elif bad and not counts["ok"]:
            flag = " ⚠️"
        if flag:
            warnings += 1
        where = "/".join(cfg.runs_in)
        summary = " · ".join(parts) if parts else "0 corridas"
        lines.append(f"{key} ({where}): {summary} — última ok {_ago(now, last_ok)}{flag}")

    unmapped = storage.unmapped_since(since)
    new_snaps = storage.snapshots_since(since)
    lines.append("")
    lines.append(f"Snapshots nuevos (cambios): {new_snaps}")
    if unmapped:
        codes = ", ".join(sorted({x.listing.style_code or "sin código" for x in unmapped}))
        lines.append(f"Códigos nuevos sin mapear: {codes} (map-code)")

    hb = schedule.heartbeat
    size_mb = storage.db_size_bytes() / 1_000_000
    pct = 100 * size_mb / hb.db_limit_mb
    db_flag = ""
    if pct >= hb.db_warn_pct:
        warnings += 1
        db_flag = f" ⚠️ pasa el {hb.db_warn_pct} %"
    lines.append(f"Base: {size_mb:.1f} MB de {hb.db_limit_mb} MB ({pct:.0f} %){db_flag}")

    if warnings:
        lines.insert(1, f"⚠️ {warnings} advertencia{'s' if warnings > 1 else ''}")
    return Heartbeat("\n".join(lines), warnings)


def maybe_send(
    storage: Storage,
    stores: StoresConfig,
    schedule: ScheduleConfig,
    now: datetime,
    *,
    automatic: list[str],
    client: TelegramClient | None,
    force: bool = False,
    dry_run: bool = False,
    is_due: bool,
    local_date: str,
) -> str | None:
    """Manda el heartbeat si toca (o si se fuerza). Devuelve qué pasó, o None si no tocaba."""
    if not (force or is_due):
        return None
    hb = build(storage, stores, schedule, now, automatic=automatic)
    if dry_run:
        print(hb.text)
        return "dry-run"
    if client is None:
        return "sin Telegram configurado (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)"
    client.send(hb.text)
    storage.kv_set(KV_KEY, local_date, now)
    return "sent"
