"""Códigos de artículo, dinero, limitador y robots.txt."""

from __future__ import annotations

import asyncio

import pytest

from running_deals.codes import dabra_code, normalize_code, strip_dabra_prefix
from running_deals.http.limiter import DomainLimiter
from running_deals.http.robots import RobotsTxt
from running_deals.money import fmt_ars, to_cents
from tests.conftest import FIX as FIXTURES
from tests.conftest import fixture_text


@pytest.mark.parametrize(
    ("raw", "brand", "expected"),
    [
        ("HF7357900", "nike", "HF7357-900"),  # newsport sin guion
        ("FD8311-300", "nike", "FD8311-300"),
        ("fd8311-300", None, "FD8311-300"),
        ("JS2579", "adidas", "JS2579"),
        (" js2579 ", None, "JS2579"),
        ("JS2579", "nike", None),  # formato adidas con marca nike
        ("HF7357900", "adidas", None),
        ("DB0129001", None, "DB0129-001"),
        ("12345", None, None),
        (None, None, None),
    ],
)
def test_normalize_code(raw: str | None, brand: str | None, expected: str | None) -> None:
    assert normalize_code(raw, brand) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ADKI4780", ("AD", "KI4780")),
        ("NIHJ9198-003", ("NI", "HJ9198-003")),
        ("KI4780", (None, "KI4780")),
    ],
)
def test_strip_dabra_prefix(raw: str, expected: tuple[str | None, str]) -> None:
    assert strip_dabra_prefix(raw) == expected


@pytest.mark.parametrize(
    ("value", "cents"),
    [
        (519999.0, 51999900),
        (264999.0, 26499900),
        (0.1 + 0.2, 30),  # sin errores de float
        ("499999.00", 49999900),
        ("$1.234,50", 123450),
        (10, 1000),
    ],
)
def test_to_cents(value: float | int | str, cents: int) -> None:
    assert to_cents(value) == cents


def test_to_cents_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        to_cents("gratis")
    with pytest.raises(ValueError):
        to_cents(-1.0)


def test_fmt_ars() -> None:
    assert fmt_ars(51999900) == "$519.999"
    assert fmt_ars(123450) == "$1.234,50"


def test_limiter_spaces_requests_per_domain() -> None:
    now = [0.0]
    sleeps: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)
        now[0] += s

    lim = DomainLimiter(4, 3, clock=lambda: now[0], sleep=fake_sleep, rand=lambda: 0.5)

    async def go() -> None:
        async with lim.slot("a.com"):
            pass
        async with lim.slot("a.com"):
            pass
        async with lim.slot("b.com"):  # otro dominio: no espera
            pass

    asyncio.run(go())
    assert sleeps == [5.5]


# ---------- robots.txt ----------

NIKE_PATHS_USED = [
    "/",
    "/api/catalog_system/pub/products/search?ft=alphafly%203&_from=0&_to=49",
    "/api/catalog_system/pub/products/search/nike-alphafly-3-fd8311-300/p",
]


@pytest.mark.parametrize("store", ["nike", "newsport"])
@pytest.mark.parametrize("path", NIKE_PATHS_USED)
def test_vtex_api_paths_allowed_by_robots(store: str, path: str) -> None:
    assert RobotsTxt(fixture_text(store, "robots.txt")).allowed(path)


@pytest.mark.parametrize("store", ["nike", "newsport"])
def test_vtex_robots_disallows_busca(store: str) -> None:
    robots = RobotsTxt(fixture_text(store, "robots.txt"))
    assert not robots.allowed("/busca/?ft=alphafly")
    assert not robots.allowed("/checkout/cart")


def test_robots_wildcards_dabra_and_adidas() -> None:
    dexter = RobotsTxt(fixture_text("dexter", "robots.txt"))
    assert not dexter.allowed("/on/demandware.store/Sites-Dexter-Site/default/Search-ShowAjax?q=x")
    assert not dexter.allowed("/buscar?q=x&pmin=0")
    assert dexter.allowed("/buscar?q=adios+pro")
    assert dexter.allowed("/zapatillas-adidas-adizero-adios-pro-4-hombre/ADKI4780.html")
    adidas = RobotsTxt(fixture_text("adidas", "robots.txt"))
    assert not adidas.allowed("/search?q=adios")
    assert not adidas.allowed("/api/products/JP6623/availability")


def test_robots_longest_rule_wins() -> None:
    robots = RobotsTxt("User-agent: *\nDisallow: /a\nAllow: /a/b\nDisallow: /x$\n")
    assert not robots.allowed("/a/c")
    assert robots.allowed("/a/b/c")
    assert not robots.allowed("/x")
    assert robots.allowed("/xy")


def test_robots_ignores_other_agents() -> None:
    robots = RobotsTxt(
        "User-agent: AdsBot-Google\nDisallow: /\n\nUser-agent: *\nDisallow: /private\n"
    )
    assert robots.allowed("/public")
    assert not robots.allowed("/private")


# ---------- códigos Dabra (dexter / moov / stockcenter) ----------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ADKI4780", ("adidas", "KI4780")),
        ("ADKJ0439", ("adidas", "KJ0439")),
        ("adjr4728", ("adidas", "JR4728")),
        ("NIHJ9198-003", ("nike", "HJ9198-003")),
        ("NIFB1309-103", ("nike", "FB1309-103")),
        ("ADF35543", ("adidas", None)),  # ojotas, formato viejo de adidas
        ("NI86N815-001", ("nike", None)),
        ("PU313995-06", ("puma", None)),
        ("ON3ME30010-299", ("on", None)),
        ("SCH150884NAT", (None, None)),
        ("LOI26400004HNG", (None, None)),
        ("OLK43245330RJ-NJ", (None, None)),
        ("ADKI478", ("adidas", None)),
        ("NIHJ9198-03", ("nike", None)),
    ],
)
def test_dabra_code(raw: str, expected: tuple[str | None, str | None]) -> None:
    assert dabra_code(raw) == expected


def _dabra_fixture_pids() -> set[str]:
    import gzip
    import re

    pids: set[str] = set()
    for store in ("dexter", "moov", "stockcenter"):
        for f in (FIXTURES / store).glob("*.html.gz"):
            html = gzip.decompress(f.read_bytes()).decode()
            pids |= set(re.findall(r'data-pid="([^"]+)"', html))
    return pids


def test_dabra_codes_on_every_real_pid() -> None:
    """Todos los data-pid reales de los fixtures: AD/NI normalizan salvo excepciones conocidas."""
    pids = _dabra_fixture_pids()
    assert len(pids) >= 100
    not_normalized = {p for p in pids if p[:2] in ("AD", "NI") and dabra_code(p)[1] is None}
    assert not_normalized == {"ADF35543", "ADF35556", "NI86N815-001"}
    for p in pids:
        brand, code = dabra_code(p)
        if code is not None:
            assert code == p[2:]  # solo se quita el prefijo
            assert brand == {"AD": "adidas", "NI": "nike"}[p[:2]]
