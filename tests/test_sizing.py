"""Talles: tablas oficiales, propuesta de Nike y validación de la heurística de Newsport."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from running_deals.config import SizeChartsConfig, TrackedConfig, VtexOptions
from running_deals.domain import SizeSystem
from running_deals.sizing import SizeNormalizer, ar_to_us, refid_suffix_us
from tests.conftest import fixture_json

NIKE_OPTS = VtexOptions(size_field="talle", size_system=SizeSystem.US)
NEWSPORT_OPTS = VtexOptions(
    size_field="Talle", size_system=SizeSystem.AR, refid_size_heuristic=True
)

NEWSPORT_FIXTURES = [
    "catalog_product_hf7357900.json.gz",
    "catalog_search_ft_alphafly.json.gz",
    "catalog_search_ft_adios_pro.json.gz",
    "catalog_search_ft_evo_sl.json.gz",
    "catalog_search_ft_vomero.json.gz",
]


def _newsport_items(brand: str, *, mens: bool = True) -> list[tuple[str, str]]:
    """(etiqueta AR, RefId) de los items de esa marca (hombre/unisex o mujer) en Newsport."""
    out = []
    for name in NEWSPORT_FIXTURES:
        for p in fixture_json("newsport", name):
            is_mens = bool({g.lower() for g in p.get("Género", [])} & {"hombre", "unisex"})
            if brand in p["brand"].lower() and is_mens == mens:
                for it in p["items"]:
                    out.append((it["Talle"][0], it["referenceId"][0]["Value"]))
    return out


# ---------- tablas ----------


def test_charts_have_sources_and_official_flag(charts: SizeChartsConfig) -> None:
    for name, chart in charts.charts.items():
        assert chart.source and chart.retrieved, name
    assert charts.charts["nike_global"].official
    assert not charts.charts["adidas_dexter"].official  # tabla de revendedor


def test_nike_global_chart_values(charts: SizeChartsConfig) -> None:
    rows = {r.us: r.foot_length_cm for r in charts.charts["nike_global"].rows}
    assert (rows["10"], rows["10.5"], rows["11"]) == ("27.1", "27.5", "27.9")


def test_nike_ar_chart_lists_box_cm_not_foot_length(charts: SizeChartsConfig) -> None:
    """La tabla AR no carga foot_length_cm: su 'largo de pie' es el CM de caja."""
    assert all(r.foot_length_cm is None for r in charts.charts["nike_ar"].rows)


# ---------- talle objetivo de Nike ----------


def test_reference_foot_length(sizes: SizeNormalizer, tracked: TrackedConfig) -> None:
    cm, chart = sizes.reference_foot_length(tracked.user.reference_fit)
    assert (cm, chart) == (Decimal("27.6"), "adidas_dexter")


def test_nike_proposal_between_two_sizes(sizes: SizeNormalizer) -> None:
    p = sizes.nike_sizes_for_foot(Decimal("27.6"))
    assert p.sizes_us == ["10.5", "11"]
    assert not p.exact


def test_nike_proposal_exact(sizes: SizeNormalizer) -> None:
    p = sizes.nike_sizes_for_foot(Decimal("27.5"))
    assert (p.sizes_us, p.exact) == (["10.5"], True)


def test_nike_sizes_not_used_until_confirmed(tracked: TrackedConfig) -> None:
    confirmed = tracked.user
    assert confirmed.nike_confirmed
    assert confirmed.sizes_for("nike") == {Decimal("10.5"), Decimal("11")}
    unconfirmed = confirmed.model_copy(update={"nike_confirmed": False})
    assert unconfirmed.sizes_for("nike") == set()
    assert unconfirmed.sizes_for("nike", include_unconfirmed=True) == {Decimal("10.5"), Decimal("11")}


# ---------- normalización por tienda ----------


@pytest.mark.parametrize(
    ("label", "expected"),
    [("9.5", "9.5"), ("10", "10"), ("H 5.5 / M 7", "5.5"), ("H 10 / M 11.5", "10"), ("XL", None)],
)
def test_nike_labels_are_us(sizes: SizeNormalizer, label: str, expected: str | None) -> None:
    info = sizes.vtex(NIKE_OPTS, brand="nike", label=label, ref_id=None)
    assert info.size_system is SizeSystem.US
    assert info.size_raw == label
    assert info.size_us == (Decimal(expected) if expected else None)


def test_refid_suffix() -> None:
    assert refid_suffix_us("HF7357900 - 100") == Decimal("10")
    assert refid_suffix_us("JS2579 - 95") == Decimal("9.5")
    assert refid_suffix_us("198729710888") is None
    assert refid_suffix_us(None) is None


def test_ar_to_us_accepts_slash_cells(charts: SizeChartsConfig) -> None:
    chart = charts.charts["nike_ar"]
    assert ar_to_us(chart, "42") == Decimal("9.5")
    assert ar_to_us(chart, "42,5") == Decimal("9.5")
    assert ar_to_us(chart, "43") == Decimal("10")
    assert ar_to_us(chart, "99") is None


# ---------- validación de la heurística de Newsport (la condición para habilitarla) ----------


def test_heuristic_flags_require_official_ar_chart(charts: SizeChartsConfig) -> None:
    for brand, flag in charts.newsport_refid_heuristic.items():
        if not flag.enabled:
            continue
        assert flag.validated_against, brand
        chart = charts.charts[flag.validated_against]
        assert chart.official and chart.brand == brand
        assert all(r.ar for r in chart.rows)


def test_heuristic_matches_official_chart_for_every_enabled_brand(charts: SizeChartsConfig) -> None:
    """Si una marca está habilitada, TODOS sus items de los fixtures tienen que coincidir."""
    for brand, flag in charts.newsport_refid_heuristic.items():
        if not flag.enabled:
            continue
        assert flag.validated_against is not None
        chart = charts.charts[flag.validated_against]
        items = _newsport_items(brand)
        assert len(items) >= 15, f"pocos items para validar {brand}"
        mismatches = [
            (label, ref) for label, ref in items if refid_suffix_us(ref) != ar_to_us(chart, label)
        ]
        assert mismatches == [], f"{brand}: la heurística no coincide con {flag.validated_against}"


def test_adidas_heuristic_disabled_without_official_ar_chart(charts: SizeChartsConfig) -> None:
    official_adidas_ar = [
        c
        for c in charts.charts.values()
        if c.brand == "adidas" and c.official and any(r.ar for r in c.rows)
    ]
    assert not official_adidas_ar
    assert charts.newsport_refid_heuristic["adidas"].enabled is False


def test_newsport_normalization(sizes: SizeNormalizer) -> None:
    nike = sizes.vtex(NEWSPORT_OPTS, brand="nike", label="43", ref_id="HF7357900 - 100")
    assert (nike.size_raw, nike.size_system, nike.size_us) == ("43", SizeSystem.AR, Decimal("10"))
    adidas = sizes.vtex(NEWSPORT_OPTS, brand="adidas", label="43", ref_id="JS2579 - 105")
    assert adidas.size_us is None  # heurística deshabilitada para adidas
    # sufijo y tabla no coinciden -> sin certeza
    wrong = sizes.vtex(NEWSPORT_OPTS, brand="nike", label="43", ref_id="HF7357900 - 105")
    assert wrong.size_us is None


def _items(store: str, name: str, code: str) -> list[dict[str, Any]]:
    p = next(x for x in fixture_json(store, name) if x["productReference"] == code)
    items: list[dict[str, Any]] = p["items"]
    return items


def test_newsport_adidas_consistent_with_dexter_table(charts: SizeChartsConfig) -> None:
    """Dato informativo (no habilita nada): el sufijo de adidas coincide con la tabla de Dexter."""
    chart = charts.charts["adidas_dexter"]
    checked = 0
    for it in _items("newsport", "catalog_search_ft_adios_pro.json.gz", "KH7343"):
        expected = ar_to_us(chart, it["Talle"][0])
        if expected is not None:
            assert refid_suffix_us(it["referenceId"][0]["Value"]) == expected
            checked += 1
    assert checked >= 5


def test_womens_suffix_is_womens_us_so_heuristic_is_off(sizes: SizeNormalizer) -> None:
    """En mujer el sufijo es US de mujer (AR 35,5 -> 60 = US M 6): no sirve como US hombre."""
    womens = _newsport_items("nike", mens=False)
    assert ("35,5", "HM5973606 - 60") in womens
    info = sizes.vtex(
        NEWSPORT_OPTS, brand="nike", label="35,5", ref_id="HM5973606 - 60", mens=False
    )
    assert info.size_us is None
