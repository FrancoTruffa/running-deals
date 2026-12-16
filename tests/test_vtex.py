"""Parser VTEX compartido: Newsport y Nike contra fixtures reales."""

from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any

import pytest

from running_deals.collectors.base import CollectorError
from running_deals.collectors.vtex import (
    classify,
    parse_product,
    pick_seller,
    promo_tags,
    seller_conflict,
)
from running_deals.config import StoresConfig, TrackedConfig, TrackedModel
from running_deals.domain import ListingStatus, SizeSystem
from running_deals.sizing import SizeNormalizer
from tests.conftest import TS, fixture_json


def _product(store: str, name: str, code: str) -> dict[str, Any]:
    p: dict[str, Any] = next(x for x in fixture_json(store, name) if x["productReference"] == code)
    return p


def _parse(store: str, product: dict[str, Any], stores: StoresConfig, sizes: SizeNormalizer):  # type: ignore[no-untyped-def]
    opts = stores.stores[store].vtex
    assert opts is not None
    return parse_product(
        product, store=store, opts=opts, sizes=sizes, ts=TS, raw_ref="raw/x.json.gz"
    )


# ---------- parsing ----------


def test_nike_parse_price_varies_by_size(stores: StoresConfig, sizes: SizeNormalizer) -> None:
    p = _parse(
        "nike", _product("nike", "catalog_search_ft_alphafly.json.gz", "FN7673-900"), stores, sizes
    )
    assert p.style_code == "FN7673-900"
    assert p.brand == "nike"
    by_size = {s.size.size_raw: s for s in p.snapshots}
    cheap = by_size["H 5.5 / M 7"]
    assert (cheap.sale_price, cheap.list_price, cheap.in_stock) == (26499900, 52999900, True)
    assert cheap.size.size_us == Decimal("5.5")
    assert by_size["H 10 / M 11.5"].sale_price == 52999900
    assert all(s.size.size_system is SizeSystem.US for s in p.snapshots)
    assert all(s.currency == "ARS" and s.raw_ref == "raw/x.json.gz" for s in p.snapshots)


def test_nike_parse_mens(stores: StoresConfig, sizes: SizeNormalizer) -> None:
    p = _parse(
        "nike", _product("nike", "catalog_search_ft_alphafly.json.gz", "FD8311-300"), stores, sizes
    )
    us = [s.size.size_us for s in p.snapshots]
    assert us[:3] == [Decimal("7"), Decimal("7.5"), Decimal("8")]
    assert all(s.seller_id == "1" for s in p.snapshots)
    assert all(s.promo_tags == {} for s in p.snapshots)


def test_newsport_parse_ar_sizes_and_code(stores: StoresConfig, sizes: SizeNormalizer) -> None:
    raw = fixture_json("newsport", "catalog_product_hf7357900.json.gz")[0]
    p = _parse("newsport", raw, stores, sizes)
    assert p.style_code == "HF7357-900"
    assert p.raw_code == "HF7357900"
    s43 = next(s for s in p.snapshots if s.size.size_raw == "43")
    assert (s43.size.size_system, s43.size.size_us) == (SizeSystem.AR, Decimal("10"))
    assert s43.sale_price == 51999900
    stock = {s.size.size_raw: s.stock_qty for s in p.snapshots if s.in_stock}
    assert stock == {"39": 10}


def test_newsport_adidas_ar43_is_my_size(stores: StoresConfig, sizes: SizeNormalizer) -> None:
    p = _parse(
        "newsport",
        _product("newsport", "catalog_search_ft_adios_pro.json.gz", "JS2579"),
        stores,
        sizes,
    )
    assert all(s.size.size_system is SizeSystem.AR for s in p.snapshots)
    mine = [s for s in p.snapshots if s.size.size_us is not None]
    assert [(s.size.size_raw, s.size.size_us) for s in mine] == [("43", Decimal("10.5"))]
    assert mine[0].sale_price == 49999900
    assert p.size_issues == []


def test_newsport_adidas_unknown_format_reported(
    stores: StoresConfig, sizes: SizeNormalizer
) -> None:
    product = copy.deepcopy(_product("newsport", "catalog_search_ft_adios_pro.json.gz", "JS2579"))
    product["items"][0]["Talle"] = ["43 1/3"]
    p = _parse("newsport", product, stores, sizes)
    odd = next(s for s in p.snapshots if s.size.size_raw == "43 1/3")
    assert odd.size.size_us is None
    assert p.size_issues == ["newsport JS2579: formato no comparable (AR): '43 1/3'"]


def test_parse_rejects_unexpected_structure(stores: StoresConfig, sizes: SizeNormalizer) -> None:
    with pytest.raises(CollectorError):
        _parse("nike", {"productName": "x"}, stores, sizes)


def test_items_with_zero_price_are_skipped(stores: StoresConfig, sizes: SizeNormalizer) -> None:
    product = copy.deepcopy(_product("nike", "catalog_search_ft_vaporfly.json.gz", "IQ3418-399"))
    product["items"][0]["sellers"][0]["commertialOffer"]["Price"] = 0
    p = _parse("nike", product, stores, sizes)
    assert len(p.snapshots) == len(product["items"]) - 1
    assert "precio 0" in p.skipped_items[0]


# ---------- sellers ----------


def _seller(
    sid: str, price: float, qty: int, *, default: bool = False, avail: bool | None = None
) -> dict[str, Any]:
    return {
        "sellerId": sid,
        "sellerDefault": default,
        "commertialOffer": {
            "Price": price,
            "ListPrice": price,
            "AvailableQuantity": qty,
            "IsAvailable": qty > 0 if avail is None else avail,
        },
    }


def test_pick_seller_prefers_default() -> None:
    sellers = [_seller("2", 100, 5), _seller("1", 120, 0, default=True)]
    assert pick_seller(sellers)["sellerId"] == "1"  # type: ignore[index]


def test_pick_seller_falls_back_to_available() -> None:
    sellers = [_seller("2", 100, 0), _seller("3", 110, 4)]
    assert pick_seller(sellers)["sellerId"] == "3"  # type: ignore[index]
    assert pick_seller([_seller("9", 1, 0)])["sellerId"] == "9"  # type: ignore[index]
    assert pick_seller([]) is None


def test_seller_conflict_only_when_prices_differ_with_stock() -> None:
    assert seller_conflict([_seller("1", 100, 1), _seller("2", 100, 3)]) is None
    assert seller_conflict([_seller("1", 100, 1), _seller("2", 90, 0)]) is None
    assert seller_conflict([_seller("1", 100, 1), _seller("2", 90, 2)]) == [
        ("1", 100.0),
        ("2", 90.0),
    ]


def test_seller_conflict_is_reported_and_default_used(
    stores: StoresConfig, sizes: SizeNormalizer
) -> None:
    product = copy.deepcopy(_product("nike", "catalog_search_ft_vaporfly.json.gz", "IQ3418-399"))
    item = product["items"][0]
    item["sellers"][0]["commertialOffer"]["AvailableQuantity"] = 3
    item["sellers"].append(_seller("marketplace-x", 199999.0, 2))
    p = _parse("nike", product, stores, sizes)
    assert p.snapshots[0].seller_id == "1"  # sellerDefault, sin regla extra
    assert len(p.seller_conflicts) == 1 and "IQ3418-399" in p.seller_conflicts[0]


# ---------- promos (payload sintético con la estructura VTEX; no hubo teasers reales) ----------

SYNTHETIC_TEASER = {
    "<Name>k__BackingField": "20% OFF con Banco X",
    "<GeneralValues>k__BackingField": {},
    "<Conditions>k__BackingField": {
        "<MinimumQuantity>k__BackingField": 0,
        "<Parameters>k__BackingField": [
            {"<Name>k__BackingField": "PaymentMethodId", "<Value>k__BackingField": "2"}
        ],
    },
    "<Effects>k__BackingField": {
        "<Parameters>k__BackingField": [
            {"<Name>k__BackingField": "PercentualDiscount", "<Value>k__BackingField": "20.0"}
        ]
    },
}


def test_promo_tags_keep_non_empty_fields_as_is(
    stores: StoresConfig, sizes: SizeNormalizer
) -> None:
    product = copy.deepcopy(_product("nike", "catalog_search_ft_vaporfly.json.gz", "IQ3418-399"))
    offer = product["items"][0]["sellers"][0]["commertialOffer"]
    offer["Teasers"] = [SYNTHETIC_TEASER]
    offer["DiscountHighLight"] = [{"<Name>k__BackingField": "3x2 en running"}]
    product["clusterHighlights"] = {"153": "Cyber Monday"}
    p = _parse("nike", product, stores, sizes)
    tags = p.snapshots[0].promo_tags
    assert set(tags) == {"Teasers", "DiscountHighLight", "clusterHighlights"}
    assert tags["Teasers"] == [SYNTHETIC_TEASER]
    # no se calcula ningún precio con la promo
    assert p.snapshots[0].sale_price == p.snapshots[1].sale_price
    assert p.snapshots[1].promo_tags == {"clusterHighlights": {"153": "Cyber Monday"}}


def test_promo_tags_empty_in_real_payloads() -> None:
    p = _product("nike", "catalog_search_ft_vaporfly.json.gz", "IQ3418-399")
    offer = p["items"][0]["sellers"][0]["commertialOffer"]
    assert promo_tags(p, offer) == {}


# ---------- clasificación ----------


def _classify(
    store: str,
    product: dict[str, Any],
    model: str,
    term: str,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
):  # type: ignore[no-untyped-def]
    parsed = _parse(store, product, stores, sizes)
    return classify(
        parsed,
        store=store,
        tracked=tracked,
        search_model=tracked.model_named(model),
        search_term=term,
    )


def test_classify_mapped_by_code_even_from_other_search(
    tracked: TrackedConfig, stores: StoresConfig, sizes: SizeNormalizer
) -> None:
    # la búsqueda "adios pro 4" trae el Pro 5: se asigna por código al Pro 5
    prod = _product("newsport", "catalog_search_ft_adios_pro.json.gz", "KI8294")
    listing, why = _classify(
        "newsport", prod, "adidas Adizero Adios Pro 4", "adios pro 4", tracked, stores, sizes
    )
    assert why is None and listing is not None
    assert (listing.status, listing.model_name) == (
        ListingStatus.MAPPED,
        "adidas Adizero Adios Pro 5",
    )


def test_classify_unmapped_with_suggestion(
    tracked: TrackedConfig, stores: StoresConfig, sizes: SizeNormalizer
) -> None:
    prod = _product("newsport", "catalog_search_ft_evo_sl.json.gz", "KJ0774")
    listing, _ = _classify(
        "newsport", prod, "adidas Adizero Evo SL", "evo sl", tracked, stores, sizes
    )
    assert listing is not None
    assert listing.status is ListingStatus.UNMAPPED
    assert listing.model_name is None
    assert listing.suggested_model == "adidas Adizero Evo SL"
    assert listing.style_code == "KJ0774"


@pytest.mark.parametrize(
    ("store", "fixture", "code", "model", "term", "reason"),
    [
        (
            "newsport",
            "catalog_search_ft_evo_sl.json.gz",
            "KI4794",
            "adidas Adizero Evo SL",
            "evo sl",
            "hombre",
        ),
        (
            "nike",
            "catalog_search_ft_vomero_premium.json.gz",
            "HM5973-003",
            "Nike Vomero Premium",
            "vomero premium",
            "hombre",
        ),
    ],
)
def test_classify_skips_other_variants_and_womens(
    store: str,
    fixture: str,
    code: str,
    model: str,
    term: str,
    reason: str,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    listing, why = _classify(
        store, _product(store, fixture, code), model, term, tracked, stores, sizes
    )
    assert listing is None
    assert why is not None and reason in why


@pytest.mark.parametrize(
    ("store", "fixture", "code", "model", "term", "variant"),
    [
        (
            "newsport",
            "catalog_search_ft_evo_sl.json.gz",
            "KI4763",
            "adidas Adizero Evo SL",
            "evo sl",
            "adidas Adizero Evo SL EXO",
        ),
        (
            "nike",
            "catalog_search_ft_vomero_premium.json.gz",
            "IH1344-300",
            "Nike Vomero Premium",
            "vomero premium",
            "Nike Vomero Premium 5",
        ),
    ],
)
def test_classify_excluded_variant_is_kept_unmapped(
    store: str,
    fixture: str,
    code: str,
    model: str,
    term: str,
    variant: str,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> None:
    """Una variante excluida por exclude_terms no se descarta en silencio: queda sin mapear con
    el modelo nuevo sugerido (no se crea sola)."""
    listing, why = _classify(
        store, _product(store, fixture, code), model, term, tracked, stores, sizes
    )
    assert why is None and listing is not None
    assert listing.status is ListingStatus.UNMAPPED
    assert (listing.model_name, listing.suggested_model) == (None, None)
    assert listing.suggested_new_model == variant


def test_classify_excluded_but_covered_by_other_tracked_model(
    tracked: TrackedConfig, stores: StoresConfig, sizes: SizeNormalizer
) -> None:
    """Excluido del Evo SL por "woven"/"tejidas", pero el Evo SL Woven está trackeado: sugerencia
    a ese modelo (sin variante nueva)."""
    for title in ("Zapatillas Adizero Evo SL Woven Hombre", "Zapatillas Adizero EVO SL Tejidas"):
        prod = copy.deepcopy(_product("newsport", "catalog_search_ft_evo_sl.json.gz", "KJ0774"))
        prod["productName"] = title
        listing, why = _classify(
            "newsport", prod, "adidas Adizero Evo SL", "evo sl", tracked, stores, sizes
        )
        assert why is None and listing is not None
        assert listing.suggested_model == "adidas Adizero Evo SL Woven"
        assert listing.suggested_new_model is None


def test_variant_name() -> None:
    from running_deals.collectors.common import variant_name

    m = TrackedModel(name="adidas Adizero Evo SL", brand="adidas", search_terms=["evo sl"])
    assert variant_name(m, "woven") == "adidas Adizero Evo SL Woven"
    assert variant_name(m, "tejidas") == "adidas Adizero Evo SL Woven"
    assert variant_name(m, "atr") == "adidas Adizero Evo SL ATR"
    assert variant_name(m, "evo sl 2") == "adidas Adizero Evo SL 2"
    n = TrackedModel(name="Nike Alphafly 3", brand="nike", search_terms=["alphafly"])
    assert variant_name(n, "next nature") == "Nike Alphafly 3 Next Nature"


def test_classify_title_must_contain_term(
    tracked: TrackedConfig, stores: StoresConfig, sizes: SizeNormalizer
) -> None:
    prod = copy.deepcopy(_product("newsport", "catalog_search_ft_evo_sl.json.gz", "KJ0774"))
    prod["productName"] = "Zapatillas Adidas Running Supernova Hombre"
    listing, why = _classify(
        "newsport", prod, "adidas Adizero Evo SL", "evo sl", tracked, stores, sizes
    )
    assert listing is None and why is not None and "no contiene" in why
