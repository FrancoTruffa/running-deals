"""Condiciones de problema (alertas operativas): las evalúa cada tick de la nube y abren un issue
con label `alerta` por tipo (ver `notify/issues.py`). El heartbeat usa los mismos umbrales.

Cada problema tiene un `kind` y un título estables: si ya hay un issue abierto con ese título se
actualiza su cuerpo; cuando la condición deja de cumplirse, se comenta "resuelto" y se cierra.
Los cuerpos usan fechas absolutas (no "hace X h") para no editar el issue en cada tick.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from running_deals.config import ScheduleConfig, StoresConfig
from running_deals.domain import DISPLAY_TZ
from running_deals.storage.base import Storage
from running_deals.ticks import cloud_ticks

LOCAL_STALE = timedelta(hours=24)  # tienda solo local (Nike) sin corrida ok
FAILING_RUNS = 3  # corridas seguidas blocked/error/abandoned o con 0 listings
TICK_GAP = timedelta(minutes=45)
TICK_GAP_WINDOW = timedelta(hours=3)  # el hueco se mira en las últimas 3 h (se resuelve solo)
TOKEN_WARN_DAYS = 14
PENDING_STALE = timedelta(hours=1)
BAD_STATUSES = ("blocked", "error", "abandoned")


@dataclass(frozen=True)
class Problem:
    kind: str  # clave estable: stale:nike, failing:dexter, tick_gap, token, db_size, captures
    title: str  # título estable del issue
    body: str


def _when(ts: datetime | None) -> str:
    return "nunca" if ts is None else ts.astimezone(DISPLAY_TZ).strftime("%d/%m %H:%M")


def local_stale(storage: Storage, key: str, now: datetime) -> datetime | None | bool:
    """Para una tienda solo local: la última corrida ok si está vencida (o None si nunca hubo);
    False si está al día."""
    last_ok = storage.last_ok_run(key)
    if last_ok is not None and now - last_ok <= LOCAL_STALE:
        return False
    return last_ok


def detect(
    storage: Storage,
    stores: StoresConfig,
    schedule: ScheduleConfig,
    now: datetime,
    *,
    automatic: list[str],
) -> list[Problem]:
    out: list[Problem] = []
    for key in automatic:
        cfg = stores.stores[key]
        if "cloud" not in cfg.runs_in:
            stale = local_stale(storage, key, now)
            if stale is not False:
                last = stale if isinstance(stale, datetime) else None
                pending = [
                    r for r in storage.runs_since(now - LOCAL_STALE) if r.store == key
                ]  # fmt: skip
                unfinished = sum(1 for r in pending if r.finished_at is None)
                out.append(
                    Problem(
                        f"stale:{key}",
                        f"[alerta] {cfg.name} sin correr",
                        f"Sin corrida ok de **{cfg.name}** en más de 24 h "
                        f"(última ok: {_when(last)}).\n\n"
                        f"Corridas en las últimas 24 h: {len(pending)}"
                        + (f" ({unfinished} sin terminar)" if unfinished else "")
                        + ".\n\nPistas: ¿Mac apagada o dormida? Revisar "
                        "`~/Library/Logs/running-deals/nike.err.log` y "
                        "`scripts/install_launchagent.sh status`.",
                    )
                )
        runs = storage.recent_runs(key, FAILING_RUNS)
        if len(runs) == FAILING_RUNS and all(
            (r.status in BAD_STATUSES) or r.n_listings == 0 for r in runs
        ):
            detail = "\n".join(
                f"- {_when(r.started_at)}: {r.status} · {r.n_listings} listings"
                + (f" · {r.error[:200]}" if r.error else "")
                for r in runs
            )
            out.append(
                Problem(
                    f"failing:{key}",
                    f"[alerta] {cfg.name}: {FAILING_RUNS} corridas seguidas con problemas",
                    f"Las últimas {FAILING_RUNS} corridas de **{cfg.name}** fallaron "
                    f"(blocked/error/abandoned o 0 listings):\n\n{detail}",
                )
            )

    ticks = [t for t in cloud_ticks(storage) if t >= now - TICK_GAP_WINDOW]
    if ticks:
        gaps = [(b - a, a) for a, b in zip(ticks, ticks[1:], strict=False)]
        gaps.append((now - ticks[-1], ticks[-1]))
        worst, since = max(gaps)
        if worst > TICK_GAP:
            expires = schedule.ops.github_token_expires
            exp = expires.strftime("%d/%m/%Y") if expires else "?"
            out.append(
                Problem(
                    "tick_gap",
                    "[alerta] Huecos en los ticks de la nube",
                    f"Hubo un hueco de {round(worst.total_seconds() / 60)} min sin ticks desde el "
                    f"{_when(since)} (últimas 3 h).\n\nRevisar pg_cron (`cron.job_run_details` / "
                    f"`net._http_response`) o si venció el token de GitHub (vence el {exp}).",
                )
            )

    expires = schedule.ops.github_token_expires
    if expires is not None:
        days = (expires - now.astimezone(DISPLAY_TZ).date()).days
        if days <= TOKEN_WARN_DAYS:
            state = "venció" if days < 0 else f"vence en {days} d"
            out.append(
                Problem(
                    "token",
                    "[alerta] Token del disparador por vencer",
                    f"El token de GitHub del disparador (pg_cron) {state}: "
                    f"{expires:%d/%m/%Y}. Rotarlo en Supabase Vault "
                    "(`docs/cloud-setup.md` §6b) y actualizar `ops.github_token_expires`.",
                )
            )

    hb = schedule.heartbeat
    size_mb = storage.db_size_bytes() / 1_000_000
    pct = 100 * size_mb / hb.db_limit_mb
    if pct >= hb.db_warn_pct:
        out.append(
            Problem(
                "db_size",
                "[alerta] Base cerca del límite",
                f"La base usa {size_mb:.0f} MB de {hb.db_limit_mb} MB "
                f"(pasa el {hb.db_warn_pct} %).",
            )
        )

    oldest = storage.capture_stats(now).oldest_pending
    if oldest is not None and now - oldest > PENDING_STALE:
        out.append(
            Problem(
                "captures",
                "[alerta] Capturas de adidas pendientes",
                f"Hay capturas sin procesar desde el {_when(oldest)}: ¿el tick no está "
                "corriendo o el procesamiento falla? Ver `running-deals captures`.",
            )
        )
    return out
