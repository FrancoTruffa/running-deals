"""Heartbeat diario por Telegram: si no llega, algo se cayó (cron, Actions, Supabase o la Mac).

Resume las últimas 24 h por tienda (ok/partial/blocked/error), la última corrida ok, códigos sin
mapear nuevos, códigos desvinculados por género, variantes nuevas detectadas, snapshots nuevos y el
tamaño de la base contra el límite del plan Free.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from running_deals.config import ScheduleConfig, StoresConfig, TrackedConfig
from running_deals.domain import DISPLAY_TZ
from running_deals.money import fmt_ars
from running_deals.notify.telegram import TelegramClient
from running_deals.storage.base import Storage, VariantRow
from running_deals.ticks import cloud_ticks

KV_KEY = "heartbeat_last_sent"
WINDOW = timedelta(hours=24)
LOCAL_STALE = timedelta(hours=24)  # una tienda solo local sin correr en 24 h: ¿Mac apagada?
TICK_GAP = timedelta(minutes=45)  # sin ticks de la nube: el disparador (pg_cron) dejó de andar
TOKEN_WARN_DAYS = 14  # aviso antes de que venza el token de GitHub del disparador
PENDING_STALE = timedelta(hours=1)  # capturas sin procesar hace más de 1 h: ¿cron parado?
CAPTURE_STATUSES = ("processed", "duplicate", "rejected", "error")
STATUSES = ("ok", "partial", "blocked", "error", "abandoned")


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
    tracked: TrackedConfig | None = None,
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
        bad = counts["blocked"] + counts["error"] + counts["abandoned"] + counts["sin terminar"]
        flag = ""
        if "cloud" not in cfg.runs_in and (last_ok is None or now - last_ok > LOCAL_STALE):
            # solo local (Nike): sin corrida ok en 24 h, haya o no corridas (19/12: "1 sin
            # terminar — última ok hace 47 h" no se marcaba)
            flag = " ⚠️ sin corrida ok en 24 h (¿Mac apagada o dormida?)"
        elif not mine:
            if "cloud" in cfg.runs_in:
                flag = " ⚠️ sin corridas"
        elif bad and not counts["ok"]:
            flag = " ⚠️"
        if flag:
            warnings += 1
        where = "/".join(cfg.runs_in)
        summary = " · ".join(parts) if parts else "0 corridas"
        lines.append(f"{key} ({where}): {summary} — última ok {_ago(now, last_ok)}{flag}")

    if tracked is not None:
        warnings += _captures(storage, tracked, now, since, lines)

    unmapped = storage.unmapped_since(since)
    new_snaps = storage.snapshots_since(since)
    lines.append("")
    lines.append(f"Snapshots nuevos (cambios): {new_snaps}")
    unmapped = [
        x for x in unmapped if not (x.listing.suggested_new_model or x.listing.unmapped_reason)
    ]
    if unmapped:
        codes = ", ".join(sorted({x.listing.style_code or "sin código" for x in unmapped}))
        lines.append(f"Códigos nuevos sin mapear: {codes} (map-code)")
    for u in storage.unlinked_codes(since):
        warnings += 1
        lines.append(
            f"⚠️ {u.style_code} desvinculado de {u.model_name} ({u.reason}): no entra en "
            "alertas; sacalo de tracked.yaml"
        )
    lines.extend(_variants(storage, since))

    warnings += _trigger(storage, schedule, now, since, lines)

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


def _trigger(
    storage: Storage, schedule: ScheduleConfig, now: datetime, since: datetime, lines: list[str]
) -> int:
    """Ticks de la nube en 24 h, el hueco más largo y el vencimiento del token del disparador."""
    warnings = 0
    expires = schedule.ops.github_token_expires
    exp_text = expires.strftime("%d/%m/%Y") if expires else "? (ops.github_token_expires)"
    ticks = [t for t in cloud_ticks(storage) if t >= since]
    if ticks:
        gaps = [b - a for a, b in zip(ticks, ticks[1:], strict=False)] + [now - ticks[-1]]
        worst = max(gaps)
        line = f"Ticks nube (24 h): {len(ticks)} · mayor hueco {_minutes(worst)}"
        if worst > TICK_GAP:
            warnings += 1
            line += (
                " ⚠️ revisar pg_cron (cron.job_run_details / net._http_response) o si venció "
                f"el token de GitHub (vence el {exp_text})"
            )
        lines.append(line)
    if expires is not None:
        days = (expires - now.astimezone(DISPLAY_TZ).date()).days
        if days < 0:
            warnings += 1
            lines.append(f"⚠️ Token de GitHub del disparador vencido el {exp_text}")
        elif days <= TOKEN_WARN_DAYS:
            warnings += 1
            lines.append(f"⚠️ Token de GitHub del disparador vence en {days} d ({exp_text})")
    return warnings


def _minutes(d: timedelta) -> str:
    m = round(d.total_seconds() / 60)
    return f"{m} min" if m < 90 else f"{m / 60:.1f} h"


def _variants(storage: Storage, since: datetime) -> list[str]:
    """Variantes excluidas por `exclude_terms` (Woven, ATR, SE…) con algún color nuevo en la
    ventana, agrupadas por modelo sugerido. No se crean solas: se suman con `add-model`."""
    groups: dict[str, list[VariantRow]] = defaultdict(list)
    for v in storage.variant_listings():
        groups[v.suggested_new_model].append(v)
    fresh = {k: rows for k, rows in groups.items() if any(r.first_seen >= since for r in rows)}
    if not fresh:
        return []
    out = ["", "Variantes nuevas detectadas (sumalas con add-model si te interesan):"]
    for name, rows in sorted(fresh.items()):
        codes = sorted({r.style_code for r in rows if r.style_code})
        prices = sorted({r.list_price for r in rows if r.list_price})
        if not prices:
            price = "sin precio"
        elif prices[0] == prices[-1]:
            price = f"lista {fmt_ars(prices[0])}"
        else:
            price = f"lista {fmt_ars(prices[0])}–{fmt_ars(prices[-1])}"
        stores = "/".join(sorted({r.store for r in rows}))
        n = len(codes)
        lines = f"• {name}: {n} color{'es' if n != 1 else ''} ({', '.join(codes)}) · {price}"
        out.append(f"{lines} · {stores}")
    return out


def _captures(
    storage: Storage, tracked: TrackedConfig, now: datetime, since: datetime, lines: list[str]
) -> int:
    """Captura manual de adidas: lo recibido en 24 h, pendientes trabadas y antigüedad por modelo.

    Un modelo nunca capturado se muestra sin advertencia (los empujones llegan en la Fase 5); uno
    que ya tuvo captura y pasó el TTL, sí.
    """
    warnings = 0
    stats = storage.capture_stats(since)
    parts = [f"{stats.by_status[s]} {s}" for s in CAPTURE_STATUSES if stats.by_status.get(s)]
    flag = ""
    if stats.oldest_pending is not None and now - stats.oldest_pending > PENDING_STALE:
        warnings += 1
        flag = f" ⚠️ pendientes {_ago(now, stats.oldest_pending)} (¿cron parado?)"
    lines.append(f"adidas (captura manual): {' · '.join(parts) or '0 capturas'}{flag}")
    ttl = timedelta(days=tracked.user.manual_capture_ttl_days)
    last = storage.last_capture_by_model()
    ages = []
    for m in tracked.models:
        if m.brand != "adidas":
            continue
        ts = last.get(m.name)
        short = m.name.removeprefix("adidas ").removeprefix("Adizero ")
        if ts is None:
            ages.append(f"{short} nunca")
            continue
        days = (now - ts).days
        if now - ts > ttl:
            warnings += 1
            ages.append(f"{short} {days} d ⚠️ vencida")
        else:
            ages.append(f"{short} {_ago(now, ts) if days < 1 else f'hace {days} d'}")
    lines.append("  " + " · ".join(ages))
    return warnings


def maybe_send(
    storage: Storage,
    stores: StoresConfig,
    schedule: ScheduleConfig,
    now: datetime,
    *,
    automatic: list[str],
    tracked: TrackedConfig | None = None,
    client: TelegramClient | None,
    force: bool = False,
    dry_run: bool = False,
    is_due: bool,
    local_date: str,
) -> str | None:
    """Manda el heartbeat si toca (o si se fuerza). Devuelve qué pasó, o None si no tocaba."""
    if not (force or is_due):
        return None
    hb = build(storage, stores, schedule, now, automatic=automatic, tracked=tracked)
    if dry_run:
        print(hb.text)
        return "dry-run"
    if client is None:
        return "sin Telegram configurado (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)"
    client.send(hb.text)
    storage.kv_set(KV_KEY, local_date, now)
    return "sent"
