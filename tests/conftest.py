"""Fixtures compartidos. Ningún test toca la red."""

from __future__ import annotations

import gzip
import json
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from running_deals.config import (
    CONFIG_DIR,
    SizeChartsConfig,
    StoresConfig,
    TrackedConfig,
    load_size_charts,
    load_stores,
    load_tracked,
)
from running_deals.http.limiter import DomainLimiter
from running_deals.http.transport import BaseTransport, RawResponse
from running_deals.sizing import SizeNormalizer
from running_deals.storage.sqlite import SqliteStorage

FIX = Path(__file__).parent / "fixtures"
TS = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)


def fixture_text(store: str, name: str) -> str:
    path = FIX / store / name
    if path.suffix == ".gz":
        return gzip.decompress(path.read_bytes()).decode()
    return path.read_text()


def fixture_json(store: str, name: str) -> Any:
    return json.loads(fixture_text(store, name))


@pytest.fixture(scope="session")
def charts() -> SizeChartsConfig:
    return load_size_charts()


@pytest.fixture(scope="session")
def sizes(charts: SizeChartsConfig, tracked: TrackedConfig) -> SizeNormalizer:
    return SizeNormalizer(charts, tracked.user.target_sizes)


@pytest.fixture(autouse=True)
def _no_ci_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Los tests corren igual en CI: el guard de GitHub Actions se prueba explícitamente."""
    for var in ("GITHUB_ACTIONS", "GITHUB_RUN_ID", "RD_STORAGE", "SUPABASE_DB_URL"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(scope="session")
def tracked() -> TrackedConfig:
    return load_tracked()


@pytest.fixture(scope="session")
def stores() -> StoresConfig:
    return load_stores()


@pytest.fixture
def storage(tracked: TrackedConfig, stores: StoresConfig) -> SqliteStorage:
    st = SqliteStorage(":memory:")
    st.init_schema()
    st.sync_stores(stores.stores)
    st.sync_models(tracked.models)
    return st


@pytest.fixture
def tracked_copy(tmp_path: Path) -> Path:
    dst = tmp_path / "tracked.yaml"
    shutil.copy(CONFIG_DIR / "tracked.yaml", dst)
    return dst


def no_wait_limiter() -> DomainLimiter:
    async def _sleep(_: float) -> None:
        return None

    return DomainLimiter(0, 0, sleep=_sleep)


# ---------- transporte falso ----------

Route = Callable[[str], RawResponse | None]


def json_response(store: str, name: str) -> RawResponse:
    return RawResponse(200, "application/json; charset=utf-8", fixture_text(store, name))


def vtex_routes(store: str, by_term: dict[str, str]) -> Route:
    """Sirve robots.txt y las búsquedas ft=<term> desde fixtures. Término desconocido -> []."""

    def route(path: str) -> RawResponse | None:
        if path == "/robots.txt":
            return RawResponse(200, "text/plain", fixture_text(store, "robots.txt"))
        u = urlparse(path)
        if u.path == "/api/catalog_system/pub/products/search":
            q = parse_qs(u.query)
            term = q.get("ft", [""])[0]
            if q.get("_from", ["0"])[0] != "0":
                return RawResponse(200, "application/json", "[]")
            if term in by_term:
                return json_response(store, by_term[term])
            return RawResponse(200, "application/json", "[]")
        return None

    return route


def html_response(store: str, name: str) -> RawResponse:
    return RawResponse(200, "text/html; charset=utf-8", fixture_text(store, name))


# Búsquedas de los modelos trackeados -> fixture de cada tienda Dabra (el resto: sin resultados).
SFCC_SEARCHES: dict[str, dict[str, str]] = {
    "dexter": {
        "adios pro 4": "search_adios_pro.html.gz",
        "adios pro 5": "search_adios_pro.html.gz",
        "evo sl": "search_evo_sl.html.gz",
        "vomero premium": "search_vomero_premium.html.gz",
    },
    "moov": {
        "adios pro 4": "search_adios_pro.html.gz",
        "adios pro 5": "search_adios_pro.html.gz",
        "evo sl": "search_evo_sl.html.gz",
    },
    "stockcenter": {
        "adios pro 4": "search_adios_pro.html.gz",
        "adios pro 5": "search_adios_pro.html.gz",
        "evo sl": "search_evo_sl.html.gz",
    },
}


def sfcc_routes(store: str, by_term: dict[str, str] | None = None) -> Route:
    """robots.txt, /buscar?q= (fixture o 'sin resultados') y las PDP que haya como fixture."""
    searches = SFCC_SEARCHES[store] if by_term is None else by_term
    products = {
        f.name.removeprefix("product_").removesuffix(".html.gz").upper(): f.name
        for f in (FIX / store).glob("product_*.html.gz")
    }

    def route(path: str) -> RawResponse | None:
        if path == "/robots.txt":
            return RawResponse(200, "text/plain", fixture_text(store, "robots.txt"))
        u = urlparse(path)
        if u.path == "/buscar":
            q = parse_qs(u.query)
            name = searches.get(q.get("q", [""])[0])
            if name is None or "start" in q:
                return html_response(store, "search_no_results_alphafly.html.gz")
            return html_response(store, name)
        pid = u.path.rsplit("/", 1)[-1].removesuffix(".html")
        if pid in products:
            return html_response(store, products[pid])
        return None

    return route


class FakeTransport(BaseTransport):
    def __init__(self, route: Route, *, open_error: Exception | None = None) -> None:
        super().__init__("https://fake.example", no_wait_limiter(), backoff_s=0)
        self.route = route
        self.open_error = open_error
        self.paths: list[str] = []
        self.closed = False

    async def open(self) -> None:
        if self.open_error:
            raise self.open_error

    async def close(self) -> None:
        self.closed = True

    async def _raw_get(self, path: str) -> RawResponse:
        self.paths.append(path)
        resp = self.route(path)
        if resp is None:
            return RawResponse(404, "text/html", "<html>no existe</html>")
        return resp
