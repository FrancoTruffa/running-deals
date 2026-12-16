"""`data-api-check`: verifica contra el Supabase real qué puede hacer la publishable key (anon).

Lo único permitido es INSERT en manual_captures (4 columnas, dentro de las constraints). Todo lo
demás tiene que fallar. Las pruebas de escritura apuntan a filas que no existen (`id=eq.-1`), así
que aunque algo estuviera mal configurado no se modifica ni se borra nada. La fila de prueba
(`script_version = 'smoke-test'`) la rechaza el siguiente tick con el motivo "prueba".

La key va solo en el header `apikey` (las keys `sb_publishable_` no son JWT) y nunca se imprime.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from running_deals.capture.process import SMOKE_TEST_VERSION

PROJECT_URL_RE = re.compile(r"^https://[a-z0-9]{20}\.supabase\.co$")
SMOKE_URL = "https://www.adidas.com.ar/data-api-check/JP6623.html"
DENIED = frozenset({401, 403, 404, 406})  # 406: schema no expuesto (PGRST106)


class DataApiConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Check:
    name: str
    expect: str  # "201" | "denegado" | "400"
    status: int
    ok: bool
    code: str | None  # código de error de PostgREST/Postgres (nunca el cuerpo entero)


def validate(url: str | None, key: str | None) -> tuple[str, str]:
    if not url or not PROJECT_URL_RE.match(url.rstrip("/")):
        raise DataApiConfigError(
            "SUPABASE_URL tiene que ser https://<ref de 20 letras>.supabase.co (Settings → API)"
        )
    if not key or not key.startswith("sb_publishable_"):
        if key and key.startswith("sb_secret_"):
            raise DataApiConfigError(
                "SUPABASE_PUBLISHABLE_KEY es una secret key: saltea RLS, no la uses acá ni en el "
                "userscript. Usá la publishable (sb_publishable_…)"
            )
        raise DataApiConfigError("SUPABASE_PUBLISHABLE_KEY tiene que empezar con sb_publishable_")
    return url.rstrip("/"), key


def _row(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "url": SMOKE_URL,
        "style_code": "JP6623",
        "payload": {"smoke": True},
        "script_version": SMOKE_TEST_VERSION,
    }
    base.update(over)
    return base


# (nombre, método, path, cuerpo, esperado)
CHECKS: list[tuple[str, str, str, Mapping[str, Any] | None, str]] = [
    ("INSERT manual_captures (smoke test)", "POST", "manual_captures", _row(), "201"),
    (
        "INSERT con URL ajena (constraint)",
        "POST",
        "manual_captures",
        _row(url="https://evil.example/x/JP6623.html"),
        "400",
    ),
    (
        "INSERT fijando status",
        "POST",
        "manual_captures",
        _row(status="processed"),
        "denegado",
    ),
    ("SELECT manual_captures", "GET", "manual_captures?select=id&limit=1", None, "denegado"),
    (
        "UPDATE manual_captures",
        "PATCH",
        "manual_captures?id=eq.-1",
        {"status": "processed"},
        "denegado",
    ),
    ("DELETE manual_captures", "DELETE", "manual_captures?id=eq.-1", None, "denegado"),
    ("SELECT price_snapshots", "GET", "price_snapshots?select=id&limit=1", None, "denegado"),
    (
        "INSERT price_snapshots",
        "POST",
        "price_snapshots",
        {"size_raw": "x"},
        "denegado",
    ),
    (
        "SELECT reference_prices",
        "GET",
        "reference_prices?select=style_code&limit=1",
        None,
        "denegado",
    ),
    ("SELECT runs", "GET", "runs?select=id&limit=1", None, "denegado"),
    (
        "RPC manual_captures_rate_limit",
        "POST",
        "rpc/manual_captures_rate_limit",
        {},
        "denegado",
    ),
    # schemas del disparador del tick (ops/supabase/tick_trigger.sql): nunca expuestos
    ("SELECT vault.decrypted_secrets", "GET", "decrypted_secrets?select=name", None, "denegado"),
    ("SELECT cron.job", "GET", "job?select=jobname&limit=1", None, "denegado"),
    ("RPC net.http_post", "POST", "rpc/http_post", {"url": "https://example.invalid"}, "denegado"),
]

# PostgREST elige el schema con Accept-Profile (GET) o Content-Profile (POST).
SCHEMA_HEADERS: dict[str, dict[str, str]] = {
    "SELECT vault.decrypted_secrets": {"Accept-Profile": "vault"},
    "SELECT cron.job": {"Accept-Profile": "cron"},
    "RPC net.http_post": {"Content-Profile": "net"},
}


def run_checks(client: httpx.Client, url: str, key: str) -> list[Check]:
    headers = {
        "apikey": key,
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    results = []
    for name, method, path, body, expect in CHECKS:
        resp = client.request(
            method,
            f"{url}/rest/v1/{path}",
            headers={**headers, **SCHEMA_HEADERS.get(name, {})},
            json=body,
        )
        code: str | None = None
        try:
            data = resp.json() if resp.content else None
            if isinstance(data, dict):
                code = str(data.get("code") or "") or None
        except ValueError:
            pass
        denied = resp.status_code in DENIED
        ok = denied if expect == "denegado" else resp.status_code == int(expect)
        results.append(Check(name, expect, resp.status_code, ok, code))
    return results
