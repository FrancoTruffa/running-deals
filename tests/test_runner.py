"""Collectors + runner + storage de punta a punta con transporte falso (sin red)."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import re
import sqlite3
from pathlib import Path

import pytest

from running_deals.config import StoreConfig, StoresConfig, TrackedConfig
from running_deals.domain import ListingStatus, RunStatus
from running_deals.http.blocking import BlockedError, block_reason, expect_json
from running_deals.http.limiter import DomainLimiter
from running_deals.http.transport import BaseTransport, RawResponse, RobotsDisallowedError
from running_deals.runner import Runner
from running_deals.sizing import SizeNormalizer
from running_deals.storage.raw import RawStore
from running_deals.storage.sqlite import SqliteStorage
from running_deals.tracked_edit import add_style_code
from tests.conftest import TS, FakeTransport, fixture_text, sfcc_routes, vtex_routes

NIKE_TERMS = {
    "alphafly": "catalog_search_ft_alphafly.json.gz",
    "vaporfly": "catalog_search_ft_vaporfly.json.gz",
    "vomero premium": "catalog_search_ft_vomero_premium.json.gz",
}
NEWSPORT_TERMS = {
    "alphafly": "catalog_search_ft_alphafly.json.gz",
    "adios pro 4": "catalog_search_ft_adios_pro.json.gz",
    "adios pro 5": "catalog_search_ft_adios_pro.json.gz",
    "evo sl": "catalog_search_ft_evo_sl.json.gz",
    "vaporfly": "catalog_search_ft_vaporfly_empty.json",
    "vomero premium": "catalog_search_ft_vomero.json.gz",
}


def _runner(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
    transports: dict[str, BaseTransport],
) -> Runner:
    def factory(store: str, cfg: StoreConfig, limiter: DomainLimiter) -> BaseTransport:
        return transports[store]

    return Runner(
        stores=stores,
        tracked=tracked,
        sizes=sizes,
        storage=storage,
        raw=RawStore(tmp_path / "raw"),
        transport_factory=factory,
        clock=lambda: TS,
    )


@pytest.fixture
def transports() -> dict[str, BaseTransport]:
    return {
        "nike": FakeTransport(vtex_routes("nike", NIKE_TERMS)),
        "newsport": FakeTransport(vtex_routes("newsport", NEWSPORT_TERMS)),
        **{s: FakeTransport(sfcc_routes(s)) for s in ("dexter", "moov", "stockcenter")},
    }


def test_run_once_end_to_end(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
    transports: dict[str, BaseTransport],
) -> None:
    runner = _runner(tmp_path, storage, tracked, stores, sizes, transports)
    results = asyncio.run(runner.run_all())
    by = {r.store: r for r in results}
    for store in ("nike", "newsport", "dexter", "moov", "stockcenter"):
        assert by[store].status is RunStatus.OK, (store, by[store].error)
    assert by["nike"].n_listings == 9  # 8 mapeados + la variante Zoom Vomero 5 Premium
    assert by["nike"].n_snapshots > 50

    # Nike: solo búsquedas de modelos Nike (la tienda no vende adidas)
    nike_paths = transports["nike"].paths  # type: ignore[attr-defined]
    assert nike_paths[0] == "/robots.txt"
    assert not any("adios" in p or "evo" in p for p in nike_paths)

    # precio distinto por talle, guardado por talle
    rows = storage.history("Nike Alphafly 3", size_us="5.5", store="nike")
    electric = [r for r in rows if r.style_code == "FN7673-900"]
    assert electric and electric[0].sale_price == 26499900 and electric[0].in_stock

    # unmapped de Newsport (KJ0774) guardado con snapshots y sugerencia
    unmapped = [
        x for x in storage.listings("newsport") if x.listing.status is ListingStatus.UNMAPPED
    ]
    plain = [x for x in unmapped if not x.listing.suggested_new_model]
    assert [x.listing.style_code for x in plain] == ["KJ0774"]
    assert plain[0].listing.suggested_model == "adidas Adizero Evo SL"
    n = storage.conn.execute(
        "SELECT count(*) FROM price_snapshots WHERE listing_id = ?", (plain[0].id,)
    ).fetchone()[0]
    assert n > 0
    # variantes excluidas por exclude_terms: guardadas con el modelo nuevo sugerido
    variants = {
        x.listing.style_code: x.listing.suggested_new_model
        for x in unmapped
        if x.listing.suggested_new_model
    }
    assert variants == {
        "DB0129-001": "Nike Alphafly 3 Next Nature",
        "KI4763": "adidas Adizero Evo SL EXO",
    }
    assert sorted(x.style_code or "" for x in by["newsport"].report.unmapped) == [
        "DB0129-001",
        "KI4763",
        "KJ0774",
    ]

    # bronze: payloads crudos y raw_ref en los snapshots
    ref = storage.conn.execute("SELECT raw_ref FROM price_snapshots LIMIT 1").fetchone()[0]
    m = re.fullmatch(r"file:((?:nike|newsport)/2026-12-15/[^#]+)#sha256:([0-9a-f]{16})", ref)
    assert m, ref
    body = gzip.decompress((tmp_path / "raw" / m.group(1)).read_bytes())
    assert body.startswith(b"[")
    assert hashlib.sha256(body).hexdigest()[:16] == m.group(2)

    # runs registradas
    runs = storage.last_runs()
    assert {r.store: r.status for r in runs} == dict.fromkeys(
        ("nike", "newsport", "dexter", "moov", "stockcenter"), "ok"
    )
    assert all(r.n_requests > 1 for r in runs)


def test_nike_listing_count_detail(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
    transports: dict[str, BaseTransport],
) -> None:
    runner = _runner(tmp_path, storage, tracked, stores, sizes, transports)
    asyncio.run(runner.run_all("nike"))
    codes = sorted(x.listing.style_code or "" for x in storage.listings("nike"))
    assert codes == sorted(
        [
            "FD8311-300",
            "FD8311-800",
            "FN7673-900",  # alphafly 3 (fixture recortado a 3)
            "IQ3418-399",
            "HF6412-601",
            "HF6412-001",  # vaporfly 4 (HF6412-503 es de mujer)
            "HQ2050-002",
            "IR2168-003",  # vomero premium
            "IH1344-300",  # Zoom Vomero 5 Premium: variante excluida, sin mapear
        ]
    )
    by = {x.listing.style_code: x.listing for x in storage.listings("nike")}
    variant = by.pop("IH1344-300")
    assert variant.status is ListingStatus.UNMAPPED
    assert variant.suggested_new_model == "Nike Vomero Premium 5"
    assert all(x.status is ListingStatus.MAPPED for x in by.values())


def test_snapshots_are_append_only(
    storage: SqliteStorage,
    tmp_path: Path,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
    transports: dict[str, BaseTransport],
) -> None:
    asyncio.run(_runner(tmp_path, storage, tracked, stores, sizes, transports).run_all("nike"))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        storage.conn.execute("UPDATE price_snapshots SET sale_price = 1")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        storage.conn.execute("DELETE FROM price_snapshots")


def test_second_run_unchanged_only_observes(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    """Misma respuesta dos veces: la segunda no inserta snapshots, solo observaciones."""

    def fresh() -> dict[str, BaseTransport]:
        return {"nike": FakeTransport(vtex_routes("nike", NIKE_TERMS))}

    (r1,) = asyncio.run(_runner(tmp_path, storage, tracked, stores, sizes, fresh()).run_all("nike"))
    n1 = storage.conn.execute("SELECT count(*) FROM price_snapshots").fetchone()[0]
    l1 = len(storage.listings("nike"))
    (r2,) = asyncio.run(
        _runner(tmp_path, storage, tracked, stores, sizes, fresh()).run_all("nike", force=True)
    )
    assert len(storage.listings("nike")) == l1
    assert storage.conn.execute("SELECT count(*) FROM price_snapshots").fetchone()[0] == n1
    assert (r2.n_snapshots, r2.n_unchanged) == (0, r1.n_snapshots)
    obs = storage.conn.execute("SELECT count(DISTINCT run_id) FROM observations").fetchone()[0]
    assert obs == 2


def test_known_listing_missing_from_search_uses_product_endpoint(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    asyncio.run(
        _runner(
            tmp_path,
            storage,
            tracked,
            stores,
            sizes,
            {"newsport": FakeTransport(vtex_routes("newsport", NEWSPORT_TERMS))},
        ).run_all("newsport")
    )
    # segunda corrida: la búsqueda de alphafly ya no trae HF7357900, pero el endpoint de producto sí
    terms = {k: v for k, v in NEWSPORT_TERMS.items() if k != "alphafly"}
    base = vtex_routes("newsport", terms)

    def route(path: str) -> RawResponse | None:
        if path.endswith("/zapatillas-nike-running-air-zoom-alphafly-3-hombre-hf7357900/p"):
            return RawResponse(
                200,
                "application/json",
                fixture_text("newsport", "catalog_product_hf7357900.json.gz"),
            )
        return base(path)

    t = FakeTransport(route)
    res = asyncio.run(
        _runner(tmp_path, storage, tracked, stores, sizes, {"newsport": t}).run_all("newsport")
    )
    assert res[0].status is RunStatus.OK
    assert any(p.endswith("hf7357900/p") for p in t.paths)


# ---------- bloqueos y aislamiento ----------


def test_blocked_store_does_not_stop_others(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    cf = fixture_text("nike", "blocked_cloudflare_403.html")
    blocked = FakeTransport(lambda path: RawResponse(403, "text/html", cf))
    ok = FakeTransport(vtex_routes("newsport", NEWSPORT_TERMS))
    res = asyncio.run(
        _runner(
            tmp_path,
            storage,
            tracked,
            stores,
            sizes,
            {
                "nike": blocked,
                "newsport": ok,
                **{s: FakeTransport(sfcc_routes(s)) for s in ("dexter", "moov", "stockcenter")},
            },
        ).run_all()
    )
    by = {r.store: r for r in res}
    assert by["nike"].status is RunStatus.BLOCKED
    assert all(by[s].status is RunStatus.OK for s in ("newsport", "dexter", "moov", "stockcenter"))
    assert len(blocked.paths) == 1  # no reintenta ante bloqueo
    assert {r.store: r.status for r in storage.last_runs()}["nike"] == "blocked"


def test_challenge_on_home_closes_browser_and_marks_blocked(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    t = FakeTransport(
        vtex_routes("nike", NIKE_TERMS), open_error=BlockedError("home: verify you are human")
    )
    res = asyncio.run(
        _runner(tmp_path, storage, tracked, stores, sizes, {"nike": t}).run_all("nike")
    )
    assert res[0].status is RunStatus.BLOCKED
    assert t.closed  # el navegador se cierra aunque falle open()
    assert t.paths == []


def test_html_instead_of_json_is_blocked(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    base = vtex_routes("nike", NIKE_TERMS)

    def route(path: str) -> RawResponse | None:
        if path.startswith("/api/"):
            return RawResponse(200, "text/html", "<html><title>Just a moment...</title></html>")
        return base(path)

    res = asyncio.run(
        _runner(tmp_path, storage, tracked, stores, sizes, {"nike": FakeTransport(route)}).run_all(
            "nike"
        )
    )
    assert res[0].status is RunStatus.BLOCKED


def test_transient_errors_are_retried_at_most_twice(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    base = vtex_routes("nike", NIKE_TERMS)
    calls = {"n": 0}

    def route(path: str) -> RawResponse | None:
        if path.startswith("/api/"):
            calls["n"] += 1
            return RawResponse(503, "text/html", "service unavailable")
        return base(path)

    res = asyncio.run(
        _runner(tmp_path, storage, tracked, stores, sizes, {"nike": FakeTransport(route)}).run_all(
            "nike"
        )
    )
    assert res[0].status is RunStatus.ERROR
    assert calls["n"] == 3  # 1 intento + 2 reintentos, y corta la tienda


def test_robots_disallowed_path_stops_store(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    def route(path: str) -> RawResponse | None:
        if path == "/robots.txt":
            return RawResponse(200, "text/plain", "User-agent: *\nDisallow: /api/\n")
        raise AssertionError(f"no debería pedir {path}")

    t = FakeTransport(route)
    res = asyncio.run(
        _runner(tmp_path, storage, tracked, stores, sizes, {"nike": t}).run_all("nike")
    )
    assert res[0].status is RunStatus.ERROR and "robots" in (res[0].error or "")
    assert t.paths == ["/robots.txt"]


def test_get_json_raises_on_robots(tmp_path: Path) -> None:
    t = FakeTransport(lambda p: RawResponse(200, "text/plain", "User-agent: *\nDisallow: /\n"))

    async def go() -> None:
        async with t:
            await t.get_json("/api/x")

    with pytest.raises(RobotsDisallowedError):
        asyncio.run(go())


@pytest.mark.parametrize(
    ("status", "body", "blocked"),
    [
        (403, "", True),
        (429, "", True),
        (200, fixture_text("adidas", "blocked_akamai_200.html"), True),
        (200, "<html><title>Just a moment...</title>", True),
        (200, "<p>Please verify you are human</p>", True),
        (200, '[{"productId": "1"}]', False),
    ],
)
def test_block_reason(status: int, body: str, blocked: bool) -> None:
    assert (block_reason(status, body) is not None) is blocked


def test_expect_json_rejects_html() -> None:
    with pytest.raises(BlockedError):
        expect_json(200, "<html></html>", "text/html")
    expect_json(200, "[]", "application/json; charset=utf-8")


# ---------- map-code ----------


def test_map_code_links_unmapped_listing(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
    tracked_copy: Path,
) -> None:
    from running_deals.config import load_tracked

    asyncio.run(
        _runner(
            tmp_path,
            storage,
            tracked,
            stores,
            sizes,
            {"newsport": FakeTransport(vtex_routes("newsport", NEWSPORT_TERMS))},
        ).run_all("newsport")
    )
    code = add_style_code(tracked_copy, "adidas Adizero Evo SL", "kj0774")
    assert code == "KJ0774"
    new = load_tracked(tracked_copy)
    assert "KJ0774" in new.model_named("adidas Adizero Evo SL").style_codes
    storage.sync_models(new.models)
    listing = next(x for x in storage.listings("newsport") if x.listing.style_code == "KJ0774")
    assert listing.listing.status is ListingStatus.MAPPED
    assert listing.listing.model_name == "adidas Adizero Evo SL"
    assert storage.history("adidas Adizero Evo SL", store="newsport")


def test_map_code_preserves_comments_and_validates(tracked_copy: Path) -> None:
    add_style_code(tracked_copy, "Nike Vaporfly 4", "HF6412-002")
    text = tracked_copy.read_text()
    assert "# Hombre — nike.com.ar" in text  # comentarios intactos
    assert re.search(r"- HF6412-002 +# agregado con map-code el \d{4}-\d{2}-\d{2}", text)
    with pytest.raises(ValueError, match="ya está asignado"):
        add_style_code(tracked_copy, "Nike Alphafly 3", "HF6412-002")
    with pytest.raises(ValueError, match="no es un código nike"):
        add_style_code(tracked_copy, "Nike Alphafly 3", "KJ0774")
    with pytest.raises(KeyError):
        add_style_code(tracked_copy, "Nike Pegasus", "HF6412-003")
    assert (
        add_style_code(tracked_copy, "Nike Vaporfly 4", "HF6412-002") == "HF6412-002"
    )  # idempotente
    assert tracked_copy.read_text().count("HF6412-002") == 1


def test_size_issues_reach_run_report(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    import json

    base = vtex_routes("newsport", NEWSPORT_TERMS)

    def route(path: str) -> RawResponse | None:
        res = base(path)
        if res is not None and "adios" in path:  # las dos búsquedas traen JS2579
            data = json.loads(res.text)
            js = next(p for p in data if p["productReference"] == "JS2579")
            js["items"][0]["Talle"] = ["43 1/3"]
            return RawResponse(200, "application/json", json.dumps(data))
        return res

    runner = _runner(tmp_path, storage, tracked, stores, sizes, {"newsport": FakeTransport(route)})
    res = asyncio.run(runner.run_all("newsport"))
    assert res[0].status is RunStatus.OK
    assert res[0].report.size_issues == ["newsport JS2579: formato no comparable (AR): '43 1/3'"]
    stored = storage.conn.execute("SELECT report FROM runs").fetchone()[0]
    assert "43 1/3" in json.loads(stored)["size_issues"][0]
    # AR 43 de adidas en Newsport queda como mi talle
    mine = storage.history("adidas Adizero Adios Pro 4", size_us="10.5", store="newsport")
    assert mine and all(r.size_raw == "43" for r in mine)


# ---------- min_interval_hours ----------


def test_min_interval_hours_skips_store_until_due(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    from datetime import timedelta

    assert stores.stores["nike"].min_interval_hours == 6
    now = {"t": TS}

    def make(in_event: bool = False) -> tuple[Runner, FakeTransport]:
        t = FakeTransport(vtex_routes("nike", NIKE_TERMS))
        r = _runner(tmp_path, storage, tracked, stores, sizes, {"nike": t})
        r.clock = lambda: now["t"]
        r.in_event = lambda _ts: in_event
        return r, t

    r, t = make()
    assert asyncio.run(r.run_all("nike"))[0].status is RunStatus.OK

    now["t"] = TS + timedelta(hours=5, minutes=59)
    r, t = make()
    res = asyncio.run(r.run_all("nike"))[0]
    assert res.status is RunStatus.SKIPPED and "6 h" in (res.error or "")
    assert t.paths == [] and not t.closed  # ni siquiera abre el navegador
    assert len(storage.last_runs()) == 1  # la omisión no se guarda como corrida

    # en ventana de evento manda el intervalo de evento (scheduler), no el de la tienda
    r, t = make(in_event=True)
    assert asyncio.run(r.run_all("nike"))[0].status is RunStatus.OK

    # --force a mano
    now["t"] += timedelta(minutes=1)
    r, t = make()
    assert asyncio.run(r.run_all("nike", force=True))[0].status is RunStatus.OK

    now["t"] += timedelta(hours=6)
    r, t = make()
    assert asyncio.run(r.run_all("nike"))[0].status is RunStatus.OK


def test_blocked_run_counts_for_min_interval(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    from datetime import timedelta

    cf = fixture_text("nike", "blocked_cloudflare_403.html")
    blocked = FakeTransport(lambda path: RawResponse(403, "text/html", cf))
    r = _runner(tmp_path, storage, tracked, stores, sizes, {"nike": blocked})
    assert asyncio.run(r.run_all("nike"))[0].status is RunStatus.BLOCKED
    r.clock = lambda: TS + timedelta(hours=1)
    assert r.too_soon("nike") is not None


def test_stores_without_interval_always_run(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    assert stores.stores["newsport"].min_interval_hours is None
    for _ in range(2):
        t = FakeTransport(vtex_routes("newsport", NEWSPORT_TERMS))
        r = _runner(tmp_path, storage, tracked, stores, sizes, {"newsport": t})
        assert asyncio.run(r.run_all("newsport"))[0].status is RunStatus.OK


def test_map_code_appends_before_blank_separator(tracked_copy: Path) -> None:
    """El código nuevo queda pegado a la lista y el separador en blanco pasa después."""
    add_style_code(tracked_copy, "adidas Adizero Evo SL", "JR4729")
    lines = tracked_copy.read_text().splitlines()
    i = next(n for n, line in enumerate(lines) if line.strip().startswith("- JR4729"))
    assert lines[i - 1].strip().startswith("- ")  # sin hueco antes
    assert lines[i + 1] == ""  # el separador pasa después
    assert "Evo SL Woven" in lines[i + 2]


# ---------------- runs_in: qué corre dónde ----------------


def test_runs_in_filters_by_where(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    r = _runner(tmp_path, storage, tracked, stores, sizes, {})
    cloud = r.runnable_stores(where="cloud")
    assert set(cloud) == {"newsport", "dexter", "moov", "stockcenter"}
    assert "nike" in r.runnable_stores(where="local")
    with pytest.raises(ValueError, match="no corre en cloud"):
        r.runnable_stores("nike", where="cloud")


def test_github_actions_never_runs_nike(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    r = _runner(tmp_path, storage, tracked, stores, sizes, {})
    with pytest.raises(ValueError, match="solo se corre con --where cloud"):
        r.runnable_stores("nike", where="local")
    with pytest.raises(ValueError, match="no corre en cloud"):
        r.runnable_stores("nike", where="cloud")
    assert "nike" not in r.runnable_stores(where="cloud")


# ---------------- bronze en la nube y debug ----------------


def test_raw_ref_in_github_actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "987")
    ref = RawStore(tmp_path / "raw").save("dexter", 5, 1, "buscar evo sl", "<html>", TS)
    assert re.fullmatch(
        r"gha:987/dexter/2026-12-15/run000005_001_buscar_evo_sl\.html\.gz"
        r"#sha256:[0-9a-f]{16}",
        ref,
    ), ref


def test_parse_failure_keeps_raw_for_debug(
    tmp_path: Path,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    """Una búsqueda que devuelve JSON con forma inesperada: el crudo va a data/debug/."""
    routes = vtex_routes("newsport", NEWSPORT_TERMS)

    def broken(path: str) -> RawResponse:
        if "ft=alphafly" in path:
            return RawResponse(200, "application/json", '{"inesperado": true}')
        return routes(path)

    r = _runner(tmp_path, storage, tracked, stores, sizes, {"newsport": FakeTransport(broken)})
    (res,) = asyncio.run(r.run_all("newsport"))
    assert res.status is RunStatus.PARTIAL
    (saved,) = r.raw.debug_saved
    assert saved.is_relative_to(tmp_path / "debug")
    assert b"inesperado" in gzip.decompress(saved.read_bytes())
    reason = saved.with_name(saved.name + ".error.txt").read_text()
    assert reason.startswith("discover Nike Alphafly 3")
