"""Userscript de adidas: build, header y extract.js en el Chrome de Playwright.

Los tests de navegador cargan el fixture con `set_content`, con el JS de la página desactivado y
**toda la red abortada** (`page.route("**/*", abort)`): ningún request sale de la máquina.
"""

from __future__ import annotations

import gzip
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from running_deals.capture.payload import CapturePayload, personal_data_reason
from running_deals.capture.process import process_pending
from running_deals.config import StoresConfig, TrackedConfig
from running_deals.sizing import SizeNormalizer
from running_deals.storage.raw import RawStore
from running_deals.storage.sqlite import SqliteStorage
from scripts.build_userscript import OUT, SRC, build

FIX = Path(__file__).parent / "fixtures"
LOC = {"hostname": "www.adidas.com.ar", "pathname": "/zapatillas-adizero-adios-pro-4/JP6623.html"}
PERSONAL = [
    "Juana",
    "Perezoso",
    "juana.perezoso@example.com",
    "CUST-99887766",
    "BSK-5544",
    "WL-1122",
    "KH7343",  # el código del carrito
    "JR4728",  # el de la wishlist
]
MANUAL = FIX / "adidas_manual"
GOLDEN = MANUAL / "product_adios_pro_4.payload.json"
# Páginas reales recortadas (scripts/trim_adidas_fixture.py) -> path de la URL
REAL_PAGES = {
    "product_adios_pro_4": "/zapatillas-adizero-adios-pro-4/JP6623.html",
    "product_evo_sl": "/zapatillas-adizero-evo-sl/JR1912.html",
    "product_sale": "/zapatillas-superstar-ii/IH9318.html",  # -20 %
    "product_sale_other_color": "/zapatillas-superstar-ii/IH9320.html",  # llegó sin recargar
    "product_sale_soldout": "/zapatillas-supernova-ease/JQ2512.html",  # -30 %, agotado
}


# ---------------- build y header (sin navegador) ----------------


def test_generated_userscript_is_up_to_date() -> None:
    assert OUT.read_text(encoding="utf-8") == build(), "corré scripts/build_userscript.py"


def _header(name: str) -> list[str]:
    text = (SRC / "header.js").read_text(encoding="utf-8")
    return re.findall(rf"^// @{name}\s+(.+)$", text, re.MULTILINE)


def test_header_permissions() -> None:
    assert _header("connect") == ["supabase.co"]  # el ref del proyecto no está en el repo
    assert _header("match") == ["https://www.adidas.com.ar/*"]
    assert sorted(_header("grant")) == [
        "GM_getValue",
        "GM_registerMenuCommand",
        "GM_setValue",
        "GM_xmlhttpRequest",
    ]
    assert _header("noframes") == [] or "@noframes" in (SRC / "header.js").read_text()
    js = (SRC / "extract.js").read_text()
    (version,) = re.findall(r'const RD_VERSION = "([^"]+)"', js)
    assert _header("version") == [version]


def test_script_never_requests_adidas() -> None:
    code = (SRC / "extract.js").read_text() + (SRC / "main.js").read_text()
    assert "fetch(" not in code and "XMLHttpRequest(" not in code and "sendBeacon" not in code
    assert code.count("GM_xmlhttpRequest(") == 1  # el único request: el INSERT a Supabase
    assert re.search(r'url:\s*base \+ "/rest/v1/manual_captures"', code)
    assert "location.assign" not in code and "location.href =" not in code  # no navega
    assert "Authorization" not in code  # la publishable key va solo en `apikey`


# ---------------- extract.js en Chrome ----------------


@pytest.fixture(scope="module")
def page() -> Iterator[Any]:
    try:
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        browser = pw.chromium.launch(channel="chrome", headless=True)
    except Exception as e:  # sin Chrome (o sin playwright): se saltean
        pytest.skip(f"sin Chrome para Playwright: {e}")
    ctx = browser.new_context(java_script_enabled=False)
    pg = ctx.new_page()
    finished: list[str] = []  # requests que llegaron a completarse (tiene que quedar vacía)
    pg.on("requestfinished", lambda r: finished.append(r.url))
    pg.route("**/*", lambda route: route.abort())
    pg.finished = finished  # type: ignore[attr-defined]
    yield pg
    browser.close()
    pw.stop()


def extract(page: Any, html: str, loc: dict[str, str] = LOC) -> dict[str, Any]:
    page.set_content(html)
    js = (SRC / "extract.js").read_text(encoding="utf-8")
    result: dict[str, Any] = page.evaluate(
        "(loc) => {\n" + js + "\nreturn extractPage(document, loc);\n}", loc
    )
    return result


def fixture(name: str) -> str:
    path = FIX / name
    if path.suffix == ".gz":
        return gzip.decompress(path.read_bytes()).decode("utf-8")
    return path.read_text(encoding="utf-8")


@pytest.mark.browser
def test_extract_synthetic_product(page: Any) -> None:
    r = extract(page, fixture("adidas_manual/synthetic_product.html"))
    assert r["status"] == "ok"
    p = r["payload"]
    assert page.title() != "EL JS DE LA PÁGINA CORRIÓ"  # el JS de la página no se ejecutó
    assert p["url"] == "https://www.adidas.com.ar" + LOC["pathname"]
    assert p["style_code"] == "JP6623"
    (prod,) = p["jsonld"]  # BreadcrumbList descartado
    assert prod == {
        "@type": "Product",
        "sku": "JP6623",
        "name": "Zapatillas Adizero Adios Pro 4",
        "color": "Verde",
        "brand": {"name": "adidas"},
        "offers": {
            "@type": "Offer",
            "price": 349999,
            "priceCurrency": "ARS",
            "availability": "InStock",
        },
    }  # sin image, description, review, aggregateRating, seller ni url
    assert p["embedded"] == {  # solo la query del producto, solo campos de producto
        "code": "JP6623",
        "name": "Zapatillas Adizero Adios Pro 4",
        "sale_price": 349999,
        "list_price": 499999,
        "color": "Green / Aurora Plum / Powder Plum",
        "gender": "M",
        "sizes": [{"label": "42 (UK 9.5)"}, {"label": "43 (UK 10)"}],
        "colors": [  # solo color-variation, sin el propio, sin imágenes ni badges
            {
                "code": "JR7088",
                "color": "Cloud White / Lucid Orange / Lucid Red",
                "list_price": 499999,
            },
            {
                "code": "KJ7036",
                "color": "Cloud White / Iron Metallic / Solar Yellow",
                "sale_price": 299999,
                "list_price": 499999,
            },
        ],
    }
    assert p["dom"] == {
        "sale_text": "Precio$ 349.999",  # no el $ 119.999 de los recomendados
        "list_text": "$ 499.999 Precio original",  # sin el badge "-30%"
        "sizes": [
            {"label": "42 (UK 9.5)", "disabled": False},
            {"label": "43 (UK 10)", "disabled": False},
            {"label": "43.5 (UK 10.5)", "disabled": True},
            {"label": "44 (UK 11)", "disabled": True},
        ],
    }
    CapturePayload.model_validate(p)  # pasa la whitelist de Python


@pytest.mark.browser
@pytest.mark.parametrize("name", REAL_PAGES)
def test_extract_real_page_matches_golden(page: Any, name: str) -> None:
    """Página real (recortada): el payload es exactamente el golden."""
    loc = {"hostname": "www.adidas.com.ar", "pathname": REAL_PAGES[name]}
    r = extract(page, fixture(f"adidas_manual/{name}.html.gz"), loc)
    assert r["status"] == "ok"
    p = {k: v for k, v in r["payload"].items() if k != "captured_at"}
    assert p == json.loads((MANUAL / f"{name}.payload.json").read_text(encoding="utf-8"))
    assert [n["@type"] for n in p["jsonld"]] == ["Product"]  # OnlineStore descartado
    assert "emailAddress" not in json.dumps(p)  # __ECOM_BAG__ nunca se lee
    CapturePayload.model_validate(p)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        # código, estado, venta, lista, mi talle, n talles, n otros colores
        ("product_evo_sl", ("JR1912", "unmapped", 279_999_00, 279_999_00, "con stock", 14, 12)),
        ("product_sale", ("IH9318", "unmapped", 175_999_00, 219_999_00, "con stock", 20, 1)),
        (
            "product_sale_other_color",
            ("IH9320", "unmapped", 219_999_00, 219_999_00, "sin stock", 20, 0),
        ),
        (
            "product_sale_soldout",
            ("JQ2512", "unmapped", 97_999_00, 139_999_00, "sin stock", 21, 0),
        ),
    ],
)
def test_real_goldens_parse(
    tracked: TrackedConfig, sizes: SizeNormalizer, name: str, expected: tuple[Any, ...]
) -> None:
    from running_deals.capture.parse import parse_capture
    from running_deals.domain import SizeSystem

    golden = json.loads((MANUAL / f"{name}.payload.json").read_text(encoding="utf-8"))
    r = parse_capture(
        CapturePayload.model_validate(golden),
        tracked=tracked,
        normalizer=sizes,
        size_system=SizeSystem.AR,
        ts=datetime.now(UTC),
    )
    got = (
        r.listing.style_code,
        r.listing.status.value,
        r.sale_price,
        r.list_price,
        r.my_size,
        len(r.snapshots),
        len(r.colors),
    )
    assert got == expected
    assert not r.issues


def test_real_sale_pages_details(tracked: TrackedConfig, sizes: SizeNormalizer) -> None:
    from running_deals.capture.parse import parse_capture
    from running_deals.domain import SizeSystem

    def parsed(name: str) -> Any:
        raw = json.loads((MANUAL / f"{name}.payload.json").read_text(encoding="utf-8"))
        return parse_capture(
            CapturePayload.model_validate(raw),
            tracked=tracked,
            normalizer=sizes,
            size_system=SizeSystem.AR,
            ts=datetime.now(UTC),
        )

    sale = parsed("product_sale")
    # el tachado visible sin el badge "-20%", y coincide con el del blob
    raw = json.loads((MANUAL / "product_sale.payload.json").read_text(encoding="utf-8"))
    assert raw["dom"]["list_text"] == "$ 219.999 Precio original"
    assert raw["embedded"]["list_price"] == 219999
    # el otro color (beige) a precio completo en product_link_list
    (beige,) = sale.colors
    assert (beige.listing.style_code, beige.snapshot.sale_price, beige.snapshot.list_price) == (
        "IH9320",
        219_999_00,
        219_999_00,
    )
    # beige, navegado sin recargar: el blob es del marrón -> sin embebido; DOM y JSON-LD propios
    other = json.loads((MANUAL / "product_sale_other_color.payload.json").read_text("utf-8"))
    assert "embedded" not in other or other["embedded"] is None
    assert other["jsonld"][0]["sku"] == "IH9320"
    # agotado: sin botones de talle; los del blob quedan sin stock por la oferta OutOfStock
    soldout = parsed("product_sale_soldout")
    assert not any(s.in_stock for s in soldout.snapshots)
    assert [s.size.size_raw for s in soldout.snapshots if s.size.size_us is not None] == ["43"]


def test_golden_parses_to_my_size(tracked: TrackedConfig, sizes: SizeNormalizer) -> None:
    from running_deals.capture.parse import parse_capture
    from running_deals.domain import SizeSystem

    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    r = parse_capture(
        CapturePayload.model_validate(golden),
        tracked=tracked,
        normalizer=sizes,
        size_system=SizeSystem.AR,
        ts=datetime.now(UTC),
    )
    assert (r.sale_price, r.list_price, r.my_size) == (499_999_00, 499_999_00, "con stock")
    assert r.listing.model_name == "adidas Adizero Adios Pro 4"
    mine = [(s.size.size_raw, s.in_stock) for s in r.snapshots if s.size.size_us is not None]
    assert mine == [("43", True)]
    assert len(r.snapshots) == 14 and not r.issues
    assert [s.in_stock for s in r.snapshots if s.size.size_raw == "46"] == [False]
    assert r.listing.color_name == "Green / Aurora Plum / Powder Plum"
    # los otros 2 colores de "Colores": un listing por código (clasificado por código), `*`.
    # JR7088 se mapeó con map-code el 2026-12-16; KJ7036 ya estaba (Newsport).
    pro4 = "adidas Adizero Adios Pro 4"
    assert [
        (
            c.listing.style_code,
            c.listing.color_name,
            c.listing.model_name,
            c.listing.suggested_model,
            c.snapshot.size.size_raw,
            c.snapshot.sale_price,
        )
        for c in r.colors
    ] == [
        ("JR7088", "Cloud White / Lucid Orange / Lucid Red", pro4, None, "*", 499_999_00),
        ("KJ7036", "Cloud White / Iron Metallic / Solar Yellow", pro4, None, "*", 499_999_00),
    ]
    assert r.colors[0].listing.url.endswith("/zapatillas-adizero-adios-pro-4/JR7088.html")


@pytest.mark.browser
def test_extract_logged_in_page_leaks_nothing(page: Any) -> None:
    r = extract(page, fixture("adidas_manual/synthetic_logged_in.html"))
    assert r["status"] == "ok"
    serialized = json.dumps(r["payload"], ensure_ascii=False)
    for value in PERSONAL:
        assert value not in serialized, value
    assert personal_data_reason(r["payload"]) is None
    assert [n["@type"] for n in r["payload"]["jsonld"]] == ["Product"]  # Person descartado
    CapturePayload.model_validate(r["payload"])


@pytest.mark.browser
def test_extract_refuses_email_in_extracted_text(page: Any) -> None:
    html = fixture("adidas_manual/synthetic_product.html").replace(
        "<span>$ 349.999</span>", "<span>juana.perezoso@example.com</span>"
    )
    r = extract(page, html)
    assert r["status"] == "personal" and "payload" not in r
    assert "juana" not in r["reason"]


@pytest.mark.browser
def test_extract_blocked_page(page: Any) -> None:
    r = extract(page, fixture("adidas/blocked_akamai_200.html"))
    assert r["status"] == "blocked"


@pytest.mark.browser
def test_extract_not_a_product(page: Any) -> None:
    html = fixture("adidas_manual/synthetic_product.html")
    assert extract(page, html, {**LOC, "pathname": "/running"})["status"] == "not_product"
    assert extract(page, html, {**LOC, "hostname": "evil.example"})["status"] == "not_product"


@pytest.mark.browser
def test_no_request_left_the_browser(page: Any) -> None:
    for name in (
        "adidas_manual/synthetic_product.html",
        "adidas_manual/product_adios_pro_4.html.gz",
        "adidas/blocked_akamai_200.html",
    ):
        extract(page, fixture(name))
    # el HTML de bloqueo pide un CSS: route lo aborta, así que ningún request se completa
    assert [u for u in page.finished if u.startswith("http")] == []


@pytest.mark.browser
def test_extract_to_snapshots_end_to_end(
    page: Any,
    storage: SqliteStorage,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
    tmp_path: Path,
) -> None:
    for name in ("synthetic_product.html", "synthetic_logged_in.html"):
        p = extract(page, fixture(f"adidas_manual/{name}"))["payload"]
        storage.insert_capture(p["url"], p["style_code"], p, p["script_version"], datetime.now(UTC))
    raw = RawStore(tmp_path / "raw", ref_prefix="file:")
    batch = process_pending(
        storage, raw, tracked=tracked, stores=stores, sizes=sizes, now=datetime.now(UTC)
    )
    assert batch.counts == {"processed": 1, "duplicate": 1}
    (first, *_) = sorted(storage.captures(), key=lambda c: c.id)
    assert (first.sale_price, first.list_price, first.my_size) == (
        349_999_00,
        499_999_00,
        "con stock",
    )
    # otros colores de la página: un listing por código con su color y su precio (KJ7036 -40%)
    by_code = {x.listing.style_code: x for x in storage.listings("adidas_manual")}
    assert set(by_code) == {"JP6623", "JR7088", "KJ7036"}
    assert by_code["KJ7036"].listing.color_name == "Cloud White / Iron Metallic / Solar Yellow"
    assert by_code["JP6623"].listing.color_name == "Green / Aurora Plum / Powder Plum"
    (kj,) = storage._all(
        "SELECT p.size_raw, p.sale_price, p.list_price, p.source FROM price_snapshots p"
        " JOIN listings l ON l.id = p.listing_id WHERE l.style_code = 'KJ7036'"
    )
    assert tuple(kj) == ("*", 299_999_00, 499_999_00, "manual_capture")
    assert first.n_snapshots == 4 + 2  # 4 talles del color capturado + 2 colores


@pytest.mark.browser
def test_extract_stale_dom_from_previous_color(page: Any) -> None:
    """adidas navega entre colores sin recargar: si el color marcado en el DOM no es el de la URL,
    ni el DOM ni el blob se usan (la página no está lista y, si se extrae igual, van vacíos)."""
    html = fixture("adidas_manual/synthetic_product.html")
    loc = {
        "hostname": "www.adidas.com.ar",
        "pathname": "/zapatillas-adizero-adios-pro-4/JR7088.html",
    }
    r = extract(page, html, loc)
    assert r["status"] == "ok"
    assert r["payload"]["dom"] == {"sizes": []}
    assert r["payload"]["embedded"] is None  # el blob es de JP6623
    js = (SRC / "extract.js").read_text(encoding="utf-8")
    ready = page.evaluate("(loc) => {\n" + js + "\nreturn rdReady(document, loc);\n}", loc)
    assert ready is False
