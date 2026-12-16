"""Registro de ticks de la nube (kv `cloud_ticks`): cuándo corrió cada uno en las últimas ~26 h.

El tick solo escribe `runs` cuando le toca a alguna tienda, así que sin esto no se ve si el
disparador (pg_cron → workflow_dispatch, con el cron de GitHub de respaldo) dejó de andar.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from running_deals.storage.base import Storage

KV_KEY = "cloud_ticks"
KEEP = timedelta(hours=26)


def cloud_ticks(storage: Storage) -> list[datetime]:
    raw = storage.kv_get(KV_KEY)
    if not raw:
        return []
    return sorted(datetime.fromisoformat(t) for t in json.loads(raw))


def record_tick(storage: Storage, now: datetime) -> None:
    keep = [t for t in cloud_ticks(storage) if t >= now - KEEP]
    keep.append(now)
    storage.kv_set(KV_KEY, json.dumps([t.isoformat(timespec="seconds") for t in keep]), now)
