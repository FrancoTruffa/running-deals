"""Scheduler: decide qué tiendas tocan en cada tick, según config/schedule.yaml y la base.

GitHub Actions dispara `running-deals tick --where cloud` cada 15 min. Casi siempre no hay nada
vencido y el tick termina enseguida. El estado vive en la base (`runs`), así que el scheduler no
necesita memoria propia y aguanta ticks perdidos o atrasados.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from running_deals.config import EventWindow, ScheduleConfig, StoreConfig

EXTRA_CHECK_WINDOW = timedelta(minutes=30)  # un chequeo extra vale si el tick llega hasta 30' tarde


@dataclass(frozen=True)
class Due:
    store: str
    reason: str


class Schedule:
    def __init__(self, cfg: ScheduleConfig) -> None:
        self.cfg = cfg
        self.tz = ZoneInfo(cfg.timezone)
        self.tolerance = timedelta(minutes=cfg.due_tolerance_minutes)

    def event_at(self, now: datetime) -> EventWindow | None:
        today = now.astimezone(self.tz).date()
        return next((e for e in self.cfg.events if e.start <= today <= e.end), None)

    def in_event(self, now: datetime) -> bool:
        return self.event_at(now) is not None

    @property
    def event_interval(self) -> timedelta:
        return timedelta(minutes=self.cfg.event_interval_minutes)

    def interval(self, store: StoreConfig, now: datetime) -> timedelta:
        """Fuera de eventos: el intervalo normal, o min_interval_hours de la tienda si es mayor.
        En eventos: el intervalo de evento (más corto), también para las tiendas con mínimo."""
        if self.in_event(now):
            return self.event_interval
        normal = timedelta(hours=self.cfg.normal_interval_hours)
        own = timedelta(hours=store.min_interval_hours) if store.min_interval_hours else normal
        return max(normal, own)

    def _extra_check(self, last: datetime, now: datetime) -> time | None:
        """Chequeo extra de evento (00:05, 00:30) que cayó después de la última corrida."""
        if not self.in_event(now):
            return None
        local_now = now.astimezone(self.tz)
        for t in self.cfg.event_extra_checks:
            at = datetime.combine(local_now.date(), t, tzinfo=self.tz)
            if last < at <= now and now - at <= EXTRA_CHECK_WINDOW:
                return t
        return None

    def due(self, key: str, store: StoreConfig, last: datetime | None, now: datetime) -> Due | None:
        if last is None:
            return Due(key, "primera corrida")
        extra = self._extra_check(last, now)
        if extra is not None:
            return Due(key, f"chequeo de evento {extra:%H:%M}")
        interval = self.interval(store, now)
        elapsed = now - last
        if elapsed + self.tolerance >= interval:
            hours = elapsed.total_seconds() / 3600
            kind = "evento" if self.in_event(now) else "normal"
            return Due(key, f"pasaron {hours:.1f} h (intervalo {kind} {_fmt(interval)})")
        return None

    def heartbeat_due(self, now: datetime, last_sent: str | None) -> bool:
        """Una vez por día, a partir de la hora configurada (hora local)."""
        local = now.astimezone(self.tz)
        if local.time() < self.cfg.heartbeat.at:
            return False
        return last_sent != local.date().isoformat()

    def local_date(self, now: datetime) -> str:
        return now.astimezone(self.tz).date().isoformat()


def _fmt(d: timedelta) -> str:
    minutes = int(d.total_seconds() // 60)
    return f"{minutes // 60} h" if minutes % 60 == 0 else f"{minutes} min"
