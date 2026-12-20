"""Dead man's switch con healthchecks.io: cada tick de la nube que termina bien hace un GET a
`HEALTHCHECKS_PING_URL` (GitHub Secret). Si los pings dejan de llegar (pg_cron caído, Actions sin
correr, tick fallando), healthchecks.io avisa por mail. Sin la variable, no hace nada.

La URL lleva un UUID que funciona como secreto: nunca se muestra en logs ni errores.
"""

from __future__ import annotations

import os

import httpx

ENV = "HEALTHCHECKS_PING_URL"


def ping(*, transport: httpx.BaseTransport | None = None) -> str:
    url = os.environ.get(ENV, "").strip()
    if not url:
        return "sin HEALTHCHECKS_PING_URL"
    try:
        with httpx.Client(timeout=10, transport=transport) as c:
            r = c.get(url)
    except httpx.HTTPError as e:
        return f"error: {type(e).__name__}"  # sin la URL
    return "ok" if r.status_code < 400 else f"error: HTTP {r.status_code}"
