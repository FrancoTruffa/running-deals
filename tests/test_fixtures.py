"""Sanidad de los fixtures grabados en la Fase 0 (sin red).

Validan que los payloads reales tengan los campos en los que se apoyan los
collectors de las fases siguientes. Si un sitio cambia y se regraban fixtures,
estos tests avisan si la estructura dejó de ser la esperada.
"""

from __future__ import annotations

import gzip
import json
import re
from pathlib import Path
from typing import Any

import pytest

FIX = Path(__file__).parent / "fixtures"

BLOCK_MARKERS = (
    "attention required! | cloudflare",
    "unable to give you access to our site",
)


def load_json(store: str, name: str) -> Any:
    return json.loads(load_text(store, name))


def load_text(store: str, name: str) -> str:
    path = FIX / store / name
    if path.suffix == ".gz":
        return gzip.decompress(path.read_bytes()).decode()
    return path.read_text()


# ---------- VTEX (newsport, nike) ----------

VTEX_CATALOG = [
    ("newsport", "catalog_product_hf7357900.json.gz"),
    ("newsport", "catalog_search_ft_alphafly.json.gz"),
    ("newsport", "catalog_search_ft_adios_pro.json.gz"),
    ("nike", "catalog_search_ft_alphafly.json.gz"),
    ("nike", "catalog_search_fq_refid_fd8311-300.json.gz"),
]


@pytest.mark.parametrize(("store", "name"), VTEX_CATALOG)
def test_vtex_catalog_has_price_stock_and_reference(store: str, name: str) -> None:
    products = load_json(store, name)
    assert isinstance(products, list) and products
    for p in products:
        assert p["productReference"]
        assert p["link"].startswith("https://")
        assert p["items"]
        for item in p["items"]:
            offer = item["sellers"][0]["commertialOffer"]
            assert isinstance(offer["Price"], (int, float))
            assert isinstance(offer["ListPrice"], (int, float))
            assert isinstance(offer["AvailableQuantity"], int)
            assert item["name"]


def test_nike_sizes_are_us_and_price_varies_by_size() -> None:
    products = load_json("nike", "catalog_search_ft_alphafly.json.gz")
    electric = next(p for p in products if p["productReference"] == "FN7673-900")
    prices = {i["sellers"][0]["commertialOffer"]["Price"] for i in electric["items"]}
    assert len(prices) > 1  # el precio puede variar por talle
    men = next(p for p in products if p["productReference"] == "FD8311-300")
    assert [i["talle"][0] for i in men["items"]][:3] == ["7", "7.5", "8"]


def test_newsport_refid_suffix_is_size_code() -> None:
    p = load_json("newsport", "catalog_product_hf7357900.json.gz")[0]
    for item in p["items"]:
        ref = item["referenceId"][0]["Value"]
        assert re.fullmatch(r"HF7357900 - \d{2,3}", ref)


def test_intelligent_search_price_range() -> None:
    data = load_json("newsport", "intelligent_search_alphafly.json.gz")
    assert data["products"][0]["priceRange"]["sellingPrice"]["lowPrice"] > 0


# ---------- SFCC (dexter, stockcenter) ----------

SFCC_PRODUCTS = [
    ("dexter", "product_adki4780.html.gz", "ADKI4780"),
    ("stockcenter", "product_adkj7042.html.gz", "ADKJ7042"),
]


@pytest.mark.parametrize(("store", "name", "pid"), SFCC_PRODUCTS)
def test_sfcc_product_page(store: str, name: str, pid: str) -> None:
    html = load_text(store, name)
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    product = next(
        d
        for d in (json.loads(b) for b in blocks)
        if isinstance(d, dict) and d.get("@type") == "Product"
    )
    assert product["sku"] == pid
    assert product["offers"]["priceCurrency"] == "ARS"
    assert float(product["offers"]["price"]) > 0
    sizes = re.findall(
        rf'<li class="([^"]*variation-attribute-size[^"]*)"[^>]*data-sku="{pid}_([0-9.]+)_1"'
        r' data-attr-value="([0-9.]+)"',
        html,
    )
    assert sizes
    assert any("disabled" not in cls for cls, _, _ in sizes)  # hay talles con stock


def test_dexter_search_jsonld_itemlist() -> None:
    html = load_text("dexter", "search_adios_pro.html.gz")
    assert '"@type":"ItemList"' in html
    assert "ADKI4780" in html


def test_dexter_no_results_marker() -> None:
    html = load_text("dexter", "search_no_results_alphafly.html.gz")
    assert "No encontramos resultados" in html


# ---------- Bloqueos ----------


@pytest.mark.parametrize(
    ("store", "name"),
    [
        ("nike", "blocked_cloudflare_403.html"),
        ("adidas", "blocked_akamai_200.html"),
        ("adidas", "blocked_akamai_curl_403.html"),
    ],
)
def test_block_pages_are_detectable(store: str, name: str) -> None:
    html = load_text(store, name).lower()
    assert any(m in html for m in BLOCK_MARKERS)


# ---------- robots.txt ----------


@pytest.mark.parametrize(
    ("store", "must_contain"),
    [
        ("newsport", "Disallow: /busca/"),
        ("nike", "Disallow: /busca/"),
        ("dexter", "Disallow: /on/demandware.store"),
        ("adidas", "Disallow: /api/products/*/availability"),
    ],
)
def test_robots_recorded(store: str, must_contain: str) -> None:
    assert must_contain in load_text(store, "robots.txt")
