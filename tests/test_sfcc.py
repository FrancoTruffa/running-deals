"""Collector SFCC (Dabra: dexter, moov, stockcenter) contra fixtures reales, sin red."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

import pytest

from running_deals.collectors.base import CollectorError
from running_deals.collectors.sfcc import SfccCollector, parse_product, parse_search
from running_deals.config import SfccOptions, StoresConfig, TrackedConfig
from running_deals.domain import ListingStatus, SizeSystem
from running_deals.http.blocking import BlockedError
from running_deals.http.robots import RobotsTxt
from running_deals.http.transport import RawResponse, RobotsDisallowedError
from running_deals.sizing import SizeNormalizer
from tests.conftest import TS, FakeTransport, fixture_text, sfcc_routes

OPTS = SfccOptions()


def _pdp(store: str, name: str, sizes: SizeNormalizer, html: str | None = None):  # type: ignore[no-untyped-def]
    return parse_product(
        html or fixture_text(store, name),
        store=store,
        url=f"https://www.{store}.com.ar/x/{name}",
        opts=OPTS,
        sizes=sizes,
        ts=TS,
        raw_ref="raw/x.html.gz",
    )


# ---------- búsqueda ----------


def test_search_with_results() -> None:
    page = parse_search(fixture_text("dexter", "search_adios_pro.html.gz"), OPTS)
    assert not page.no_results and page.total == 7
    by = {t.pid: t for t in page.tiles}
    assert list(by) == [
        "ADKI4780", "ADKJ7041", "ADKJ7042", "ADKI1471", "ADJS2580", "ADKH7343", "ADKJ7040",
    ]  # fmt: skip
    t = by["ADKH7343"]
    assert (t.brand, t.style_code) == ("adidas", "KH7343")
    assert t.title == "Zapatillas Running adidas Adizero Adios Pro 4 Hombre"
    assert t.path == "/zapatillas-running-adidas-adizero-adios-pro-4-hombre/ADKH7343.html"
    assert (t.sale_price, t.list_price) == (49999900, 49999900)


def test_search_tile_with_strike_price() -> None:
    page = parse_search(fixture_text("stockcenter", "search_running_start24.html.gz"), OPTS)
    assert page.total == 1294 and len(page.tiles) == 24
    vomero = next(t for t in page.tiles if t.pid == "NIFB1309-103")
    assert (vomero.brand, vomero.style_code) == ("nike", "FB1309-103")
    assert (vomero.sale_price, vomero.list_price) == (17999900, 30999900)
    others = next(t for t in page.tiles if t.pid == "ON3ME30010-299")
    assert (others.brand, others.style_code) == ("on", None)


@pytest.mark.parametrize(
    ("store", "name", "filler"),
    [
        ("dexter", "search_no_results_alphafly.html.gz", 10),  # Dexter muestra relleno
        ("dexter", "search_no_results_kj0774.html.gz", 0),
        ("moov", "search_no_results_alphafly.html.gz", 0),
        ("stockcenter", "search_no_results_alphafly.html.gz", 0),
    ],
)
def test_no_results_discards_filler(store: str, name: str, filler: int) -> None:
    page = parse_search(fixture_text(store, name), OPTS)
    assert page.no_results and page.tiles == [] and page.total == 0
    assert page.filler_discarded == filler


def test_unexpected_search_page_is_an_error() -> None:
    with pytest.raises(CollectorError, match="sin marcador"):
        parse_search("<html><body><div class='x'>mantenimiento</div></body></html>", OPTS)
    html = fixture_text("dexter", "search_adios_pro.html.gz").replace("data-pid=", "data-x=")
    with pytest.raises(CollectorError, match="no hay tiles"):
        parse_search(html, OPTS)


# ---------- PDP ----------


def test_pdp_adidas_dexter(sizes: SizeNormalizer) -> None:
    p = _pdp("dexter", "product_adki4780.html.gz", sizes)
    assert (p.product_id, p.style_code, p.brand) == ("ADKI4780", "KI4780", "adidas")
    assert p.title == "Zapatillas adidas Adizero Adios Pro 4 Hombre"
    assert p.genders == ["hombre"]
    # precio del producto, no el de los recomendados del carrusel
    assert {(s.sale_price, s.list_price) for s in p.snapshots} == {(49999900, 49999900)}
    assert all(s.size.size_system is SizeSystem.AR and s.stock_qty is None for s in p.snapshots)
    mine = [s for s in p.snapshots if s.size.size_us is not None]
    assert [(s.size.size_raw, s.size.size_us) for s in mine] == [("43", Decimal("10.5"))]
    assert p.size_issues == []
    stock = {s.size.size_raw: s.in_stock for s in p.snapshots}
    assert stock["37.5"] is False  # li.disabled


def test_pdp_price_ignores_recommendation_carousel(sizes: SizeNormalizer) -> None:
    p = _pdp("stockcenter", "product_adkj7042.html.gz", sizes)  # tiene carrusel con otros precios
    assert {s.sale_price for s in p.snapshots} == {54999900}
    assert p.genders == ["mujer"]


@pytest.mark.parametrize(
    ("store", "name", "sale", "lst"),
    [
        ("stockcenter", "product_nifb1309-103.html.gz", 17999900, 30999900),
        ("moov", "product_nihf1553-301.html.gz", 23999900, 34999900),
    ],
)
def test_pdp_strike_through_price(
    store: str, name: str, sale: int, lst: int, sizes: SizeNormalizer
) -> None:
    """Precio tachado real (Fase 2): `.strike-through.list .value` dentro de `.sales`."""
    p = _pdp(store, name, sizes)
    assert {(s.sale_price, s.list_price) for s in p.snapshots} == {(sale, lst)}


def test_pdp_nike_us_from_tooltip(sizes: SizeNormalizer) -> None:
    p = _pdp("stockcenter", "product_nifb1309-103.html.gz", sizes)
    by = {s.size.size_raw: s.size for s in p.snapshots}
    assert by["43"].size_us == Decimal("10")
    assert by["43.5"].size_us == Decimal("10.5")
    assert by["44"].size_us == Decimal("11")
    assert by["38-38.5"].size_us == Decimal("6.5")  # AR combinado, el US del tooltip es claro
    assert by["51.5"].size_us is None  # sin tooltip
    assert p.size_issues == [
        "stockcenter FB1309-103: AR '51.5' sin equivalencia US clara (tooltip: None)"
    ]


def test_pdp_adidas_tooltip_inconsistent_is_null_and_reported(sizes: SizeNormalizer) -> None:
    html = fixture_text("stockcenter", "product_adkh7343.html.gz")
    assert html.count("<div>UK : 10</div>") == 1
    p = _pdp("stockcenter", "x", sizes, html.replace("<div>UK : 10</div>", "<div>UK : 9.5</div>"))
    s43 = next(s for s in p.snapshots if s.size.size_raw == "43")
    assert s43.size.size_us is None
    assert p.size_issues == ["stockcenter KH7343: AR 43 coincide pero el tooltip dice UK 9.5"]


def test_pdp_adidas_fraction_is_null_and_reported(sizes: SizeNormalizer) -> None:
    html = fixture_text("stockcenter", "product_adkh7343.html.gz")
    html = html.replace('data-attr-value="43"', 'data-attr-value="43 1/3"')
    p = _pdp("stockcenter", "x", sizes, html)
    assert all(s.size.size_us is None for s in p.snapshots)
    assert p.size_issues == ["stockcenter KH7343: formato no comparable (AR): '43 1/3'"]


def test_pdp_without_detail_is_an_error(sizes: SizeNormalizer) -> None:
    with pytest.raises(CollectorError, match="product-detail"):
        _pdp("dexter", "x", sizes, fixture_text("dexter", "search_adios_pro.html.gz"))


def test_sfcc_size_rules(sizes: SizeNormalizer) -> None:
    tip = {"US": "10.5", "UK": "10", "EU": "44", "CM": "27.6"}
    assert sizes.sfcc(brand="adidas", label="43", tooltip=tip).size_us == Decimal("10.5")
    assert sizes.sfcc(brand="adidas", label="43", tooltip={}).size_us == Decimal("10.5")
    assert sizes.sfcc(brand="adidas", label="42", tooltip=tip).size_us is None
    womens = sizes.sfcc(brand="adidas", label="43", tooltip=tip, mens=False)
    assert womens.size_us is None and womens.issue and "mujer" in womens.issue
    nike = sizes.sfcc(brand="nike", label="45-45.5", tooltip={"US": "12"})
    assert (nike.size_raw, nike.size_us) == ("45-45.5", Decimal("12"))
    odd = sizes.sfcc(brand="nike", label="44", tooltip={"US": "11/11.5"})
    assert odd.size_us is None and odd.issue
    assert sizes.sfcc(brand="puma", label="43", tooltip=tip).size_us is None


# ---------- transporte y robots ----------


def test_dabra_robots_paths() -> None:
    robots = RobotsTxt(fixture_text("dexter", "robots.txt"))
    assert robots.allowed("/buscar?q=adios%20pro")
    assert robots.allowed("/buscar?q=running&start=24&sz=24")
    assert robots.allowed("/zapatillas-adidas-adizero-adios-pro-4-hombre/ADKI4780.html")
    assert not robots.allowed("/on/demandware.store/Sites-Dexter-Site/default/Search-UpdateGrid")
    assert not robots.allowed("/buscar?q=running&srule=most-sold")


def test_get_text_never_requests_demandware_store() -> None:
    t = FakeTransport(sfcc_routes("moov"))  # su robots no tiene el comodín *demandware.store*

    async def go() -> None:
        async with t:
            await t.get_text("/x/on/demandware.store/Product-Variation?pid=1")

    with pytest.raises(RobotsDisallowedError, match="demandware.store"):
        asyncio.run(go())
    assert t.paths == []


@pytest.mark.parametrize(
    "resp",
    [
        RawResponse(200, "text/html", "<html><title>Just a moment...</title></html>"),
        RawResponse(403, "text/html", "<html>forbidden</html>"),
        RawResponse(200, "application/json", "[]"),
    ],
)
def test_get_text_blocked(resp: RawResponse) -> None:
    def route(path: str) -> RawResponse:
        if path == "/robots.txt":
            return RawResponse(200, "text/plain", "User-agent: *\nDisallow:\n")
        return resp

    async def go() -> None:
        async with FakeTransport(route) as t:
            await t.get_text("/buscar?q=x")

    with pytest.raises(BlockedError):
        asyncio.run(go())


# ---------- collector ----------


def _collector(
    store: str,
    t: FakeTransport,
    stores: StoresConfig,
    sizes: SizeNormalizer,
    tracked: TrackedConfig,
) -> SfccCollector:
    return SfccCollector(
        store,
        stores.stores[store],
        t,
        sizes,
        tracked,
        lambda label, body: f"{label}.html.gz",
        now=lambda: TS,
    )


def test_collector_filler_never_fetches_pdps(
    stores: StoresConfig, sizes: SizeNormalizer, tracked: TrackedConfig
) -> None:
    t = FakeTransport(sfcc_routes("dexter"))
    c = _collector("dexter", t, stores, sizes, tracked)

    async def go() -> list[object]:
        async with t:
            return list(await c.discover(tracked.model_named("Nike Alphafly 3")))

    assert asyncio.run(go()) == []
    assert t.paths == ["/robots.txt", "/buscar?q=alphafly"]  # los 10 tiles de relleno no se abren
    assert any("relleno" in s for s in c.report.skipped)


def test_collector_moov_unrelated_results_never_fetch_pdps(
    stores: StoresConfig, sizes: SizeNormalizer, tracked: TrackedConfig
) -> None:
    t = FakeTransport(sfcc_routes("moov"))
    c = _collector("moov", t, stores, sizes, tracked)

    async def go() -> list[object]:
        async with t:
            return list(await c.discover(tracked.model_named("adidas Adizero Adios Pro 4")))

    assert asyncio.run(go()) == []
    assert t.paths == ["/robots.txt", "/buscar?q=adios%20pro%204"]


def test_collector_stockcenter_evo_sl(
    stores: StoresConfig, sizes: SizeNormalizer, tracked: TrackedConfig
) -> None:
    t = FakeTransport(sfcc_routes("stockcenter"))
    c = _collector("stockcenter", t, stores, sizes, tracked)

    async def go() -> list[object]:
        async with t:
            return list(await c.discover(tracked.model_named("adidas Adizero Evo SL")))

    listings = asyncio.run(go())
    # JR4728 ("Adizero EVO SL Hombre") se mapeó con map-code
    assert [(x.style_code, x.status) for x in listings] == [("JR4728", ListingStatus.MAPPED)]  # type: ignore[attr-defined]
    assert not c.report.unmapped
    # KJ0439 no dice el género en el título: se abre la PDP, que dice Mujer, y se descarta
    assert "/zapatillas-adidas-adizero-evo-sl/ADKJ0439.html" in t.paths
    assert any("KJ0439" in s and "mujer" in s for s in c.report.skipped)
    # las de mujer por título no se abren
    assert not any("KI4794" in p for p in t.paths)


def test_collector_stockcenter_unknown_code_is_unmapped(
    stores: StoresConfig, sizes: SizeNormalizer, tracked: TrackedConfig
) -> None:
    """Sin JR4728 en style_codes, el tile pasa por título y queda unmapped con sugerencia."""
    models = [
        m.model_copy(update={"style_codes": [c for c in m.style_codes if c != "JR4728"]})
        for m in tracked.models
    ]
    tracked = tracked.model_copy(update={"models": models})
    t = FakeTransport(sfcc_routes("stockcenter"))
    c = _collector("stockcenter", t, stores, sizes, tracked)

    async def go() -> list[object]:
        async with t:
            return list(await c.discover(tracked.model_named("adidas Adizero Evo SL")))

    listings = asyncio.run(go())
    assert [(x.style_code, x.status) for x in listings] == [("JR4728", ListingStatus.UNMAPPED)]  # type: ignore[attr-defined]
    assert c.report.unmapped[0].suggested_model == "adidas Adizero Evo SL"


def test_collector_paginates_with_start_and_sz(
    stores: StoresConfig, sizes: SizeNormalizer, tracked: TrackedConfig
) -> None:
    t = FakeTransport(sfcc_routes("stockcenter", {"evo sl": "search_running_start24.html.gz"}))
    c = _collector("stockcenter", t, stores, sizes, tracked)

    async def go() -> None:
        async with t:
            await c.discover(tracked.model_named("adidas Adizero Evo SL"))

    asyncio.run(go())
    assert "/buscar?q=evo%20sl&start=24&sz=24" in t.paths
    assert not any("demandware" in p or "srule" in p for p in t.paths)


def test_collector_snapshot_of_known_listing_and_gone_product(
    tmp_path: Path, stores: StoresConfig, sizes: SizeNormalizer, tracked: TrackedConfig
) -> None:
    from running_deals.domain import Listing

    t = FakeTransport(sfcc_routes("dexter"))
    c = _collector("dexter", t, stores, sizes, tracked)
    known = Listing(
        store="dexter",
        store_product_id="ADKI4780",
        url="https://www.dexter.com.ar/zapatillas-adidas-adizero-adios-pro-4-hombre/ADKI4780.html",
        title="x",
        style_code="KI4780",
        brand="adidas",
        model_name="adidas Adizero Adios Pro 4",
        status=ListingStatus.MAPPED,
        suggested_model=None,
    )
    gone = Listing(
        **{
            **known.__dict__,
            "store_product_id": "ADKJ9999",
            "url": "https://www.dexter.com.ar/x/ADKJ9999.html",
        }
    )

    async def go() -> tuple[int, int]:
        async with t:
            return len(await c.snapshot(known)), len(await c.snapshot(gone))

    n_known, n_gone = asyncio.run(go())
    assert n_known == 16 and n_gone == 0
    assert any("ADKJ9999" in n for n in c.report.notes)
