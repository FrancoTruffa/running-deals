"""Userscript de adidas: build, header y extract.js en el Chrome de Playwright.

Los tests de navegador cargan el fixture con `set_content`, con el JS de la página desactivado y
**toda la red abortada** (`page.route("**/*", abort)`): ningún request sale de la máquina.
"""

from __future__ import annotations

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
    "KH7343",  # el código del carrito
    "JR4728",  # el de la wishlist
]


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
    return (FIX / name).read_text(encoding="utf-8")


@pytest.mark.browser
def test_extract_synthetic_product(page: Any) -> None:
    r = extract(page, fixture("adidas_manual/synthetic_product.html"))
    assert r["status"] == "ok"
    p = r["payload"]
    assert page.title() != "EL JS DE LA PÁGINA CORRIÓ"  # el JS de la página no se ejecutó
    assert p["url"] == "https://www.adidas.com.ar" + LOC["pathname"]
    assert p["style_code"] == "JP6623" and p["embedded"] is None
    (prod,) = p["jsonld"]  # BreadcrumbList descartado
    assert prod == {
        "@type": "Product",
        "sku": "JP6623",
        "name": "Zapatillas Adizero Adios Pro 4",
        "color": "Cloud White",
        "brand": {"name": "adidas"},
        "offers": {
            "@type": "Offer",
            "price": 349999,
            "priceCurrency": "ARS",
            "availability": "https://schema.org/InStock",
        },
    }  # sin image, description, review, aggregateRating, seller ni url
    assert p["dom"] == {
        "sale_text": "$349.999",
        "list_text": "$499.999",
        "sizes": [
            {"label": "42", "disabled": False},
            {"label": "43", "disabled": False},
            {"label": "43 1/3", "disabled": True},
            {"label": "44", "disabled": True},
        ],
    }
    CapturePayload.model_validate(p)  # pasa la whitelist de Python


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
        "$349.999</div>", "juana.perezoso@example.com</div>"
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
    for name in ("adidas_manual/synthetic_product.html", "adidas/blocked_akamai_200.html"):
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
