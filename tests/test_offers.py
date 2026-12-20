"""Fase 5: reglas de ofertas con series sintéticas, agrupación, antispam, texto, bancos,
empujones y la orquestación en el tick. Sin red: Telegram es un cliente falso."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from running_deals.config import (
    BankPromosConfig,
    EventWindow,
    RulesConfig,
    StoresConfig,
    TrackedConfig,
    load_bank_promos,
    load_rules,
)
from running_deals.offers import alerts as A
from running_deals.offers import nudges as N
from running_deals.offers.bank import best_effective
from running_deals.offers.engine import Hit, evaluate, price_since, time_weighted_median
from running_deals.offers.run import OffersContext, preview_messages, run_offers
from running_deals.storage.base import AlertRow, ReferenceRow, RulePoint
from running_deals.storage.sqlite import SqliteStorage

NOW = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)  # 12:00 en Córdoba
ALPHA = "Nike Alphafly 3"
PRO4 = "adidas Adizero Adios Pro 4"
PRO5 = "adidas Adizero Adios Pro 5"
RULES = RulesConfig()
_ids = iter(range(1, 10_000))


def pt(
    *,
    days_ago: float,
    sale: int,
    lst: int = 500_000,
    listing: int = 1,
    store: str = "nike",
    kind: str = "official_brand",
    model: str = ALPHA,
    brand: str = "nike",
    code: str = "FD8311-800",
    size_us: str | None = "10.5",
    size_raw: str | None = None,
    stock: bool = True,
    color: str | None = "Naranja",
    seen_ago_h: float = 1,
) -> RulePoint:
    return RulePoint(
        listing_id=listing,
        snapshot_id=next(_ids),
        ts=NOW - timedelta(days=days_ago),
        store=store,
        store_kind=kind,
        url=f"https://{store}.test/{code}",
        style_code=code,
        color_name=color,
        model_name=model,
        brand=brand,
        last_seen=NOW - timedelta(hours=seen_ago_h),
        size_raw=size_raw or (size_us or "?"),
        size_us=size_us,
        list_price=lst * 100,  # los tests escriben pesos; la base guarda centavos
        sale_price=sale * 100,
        in_stock=stock,
    )


def mkref(code: str, pesos: int, source: str, age_days: int) -> ReferenceRow:
    return ReferenceRow(code, NOW - timedelta(days=age_days), pesos * 100, source, age_days)


def ev(points: list[RulePoint], tracked: TrackedConfig, refs: list[ReferenceRow] | None = None,
       rules: RulesConfig = RULES) -> list[Hit]:  # fmt: skip
    return evaluate(
        sorted(points, key=lambda p: p.ts), refs or [], tracked=tracked, rules=rules, now=NOW
    ).hits


def rules_of(hits: list[Hit], code: str = "FD8311-800", size: str = "10.5") -> list[str]:
    return next((h.rules for h in hits if h.code == code and h.size_us == size), [])


# ---------------- mediana ponderada por tiempo ----------------


def test_time_weighted_median_weights_by_duration() -> None:
    # 1 día a 100, 9 días a 200: la mediana simple de los snapshots sería 150 (o 100/200);
    # ponderada por tiempo es 200
    pts = [pt(days_ago=10, sale=100), pt(days_ago=9, sale=200)]
    assert time_weighted_median(pts, NOW - timedelta(days=60), NOW) == 200_00
    # 9 días a 100 y 1 a 200 -> 100
    pts = [pt(days_ago=10, sale=100), pt(days_ago=1, sale=200)]
    assert time_weighted_median(pts, NOW - timedelta(days=60), NOW) == 100_00


def test_time_weighted_median_clips_to_window() -> None:
    pts = [pt(days_ago=100, sale=100), pt(days_ago=5, sale=300)]
    # dentro de 60 días: 55 a 100 y 5 a 300
    assert time_weighted_median(pts, NOW - timedelta(days=60), NOW) == 100_00
    assert time_weighted_median(pts, NOW - timedelta(days=4), NOW) == 300_00


def test_price_since_ignores_stock_only_changes() -> None:
    pts = [
        pt(days_ago=5, sale=500_000),
        pt(days_ago=3, sale=300_000),
        pt(days_ago=2, sale=300_000, stock=False),
        pt(days_ago=1, sale=300_000),
    ]
    assert price_since(pts) == NOW - timedelta(days=3)


# ---------------- filtros ----------------


def test_only_my_sizes_with_stock(tracked: TrackedConfig) -> None:
    pts = [
        pt(days_ago=1, sale=300_000, size_us="7", listing=1),  # no es mi talle (HF6412 de mujer)
        pt(days_ago=1, sale=300_000, size_us=None, size_raw="H 7 / M 8.5", listing=2),
        pt(days_ago=1, sale=300_000, size_us="11", stock=False, listing=3),
        pt(days_ago=1, sale=300_000, size_us="11", listing=4),
    ]
    res = evaluate(pts, [], tracked=tracked, rules=RULES, now=NOW)
    assert [(h.size_us, h.store) for h in res.hits] == [("11", "nike")]
    assert res.evaluated == 1
    # sin stock no es hit, pero la clave cuenta como vista (cierra una alerta abierta)
    assert f"{ALPHA}|11|FD8311-800" in res.fresh_keys


def test_stale_listing_is_not_evaluated(tracked: TrackedConfig) -> None:
    res = evaluate(
        [pt(days_ago=3, sale=300_000, seen_ago_h=48)], [], tracked=tracked, rules=RULES, now=NOW
    )
    assert res.hits == [] and res.fresh_keys == set()


# ---------------- reglas ----------------


def test_cold_start_official_store(tracked: TrackedConfig) -> None:
    # nike.com.ar: la lista es la referencia oficial
    assert "cold_start" in rules_of(ev([pt(days_ago=1, sale=344_499, lst=529_999)], tracked))
    assert "cold_start" not in rules_of(ev([pt(days_ago=1, sale=400_000, lst=529_999)], tracked))


def test_cold_start_reseller_needs_matching_list(tracked: TrackedConfig) -> None:
    kw: dict[str, Any] = {"store": "dexter", "kind": "reseller", "model": PRO4, "brand": "adidas",
                          "code": "JP6623", "size_raw": "43"}  # fmt: skip
    inflated_list = pt(days_ago=1, sale=330_000, lst=700_000, **kw)
    assert ev([inflated_list], tracked) == []  # sin nada contra qué validar la lista
    ref = mkref("JP6623", 499_999, "manual_capture", 0)
    # lista 700k vs oficial 500k: no coincide -> no es arranque en frío (sí "contra el oficial")
    assert rules_of(ev([inflated_list], tracked, [ref]), "JP6623") == ["official"]
    ok = pt(days_ago=1, sale=330_000, lst=510_000, **kw)
    assert "cold_start" in rules_of(ev([ok], tracked, [ref]), "JP6623")
    # o contra otra tienda con el mismo código
    other = pt(days_ago=1, sale=510_000, lst=505_000, **{**kw, "store": "moov"}, listing=9)
    assert "cold_start" in rules_of(ev([ok, other], tracked), "JP6623")


def test_cold_start_only_while_history_is_short(tracked: TrackedConfig) -> None:
    pts = [pt(days_ago=30, sale=500_000), pt(days_ago=1, sale=340_000)]
    assert "cold_start" not in rules_of(ev(pts, tracked))


def test_historical_min_needs_coverage_and_strict_new_min(tracked: TrackedConfig) -> None:
    long = [
        pt(days_ago=40, sale=450_000),
        pt(days_ago=20, sale=420_000),
        pt(days_ago=1, sale=410_000),
    ]
    assert "historical_min" in rules_of(ev(long, tracked))
    tie = [
        pt(days_ago=40, sale=410_000),
        pt(days_ago=20, sale=450_000),
        pt(days_ago=1, sale=410_000),
    ]
    assert "historical_min" not in rules_of(ev(tie, tracked))
    short = [pt(days_ago=10, sale=450_000), pt(days_ago=1, sale=410_000)]
    assert "historical_min" not in rules_of(ev(short, tracked))


def test_median_rule_needs_coverage(tracked: TrackedConfig) -> None:
    pts = [pt(days_ago=30, sale=500_000), pt(days_ago=1, sale=390_000)]
    assert "median" in rules_of(ev(pts, tracked))
    # 1 día de historia (el falso positivo del dry-run del 17/12): no alcanza
    short = [pt(days_ago=1.2, sale=500_000), pt(days_ago=1, sale=300_000)]
    assert "median" not in rules_of(ev(short, tracked))
    small = [pt(days_ago=30, sale=500_000), pt(days_ago=1, sale=420_000)]  # -16 %
    assert "median" not in rules_of(ev(small, tracked))


def test_official_rule_only_for_resellers_with_valid_reference(tracked: TrackedConfig) -> None:
    kw: dict[str, Any] = {"store": "newsport", "kind": "reseller", "days_ago": 30}
    p = pt(sale=390_000, lst=390_000, **kw)  # sin descuento sobre su propia lista
    fresh = mkref("FD8311-800", 529_999, "nike_official", 0)
    assert "official" in rules_of(ev([p], tracked, [fresh]))
    old = mkref("FD8311-800", 529_999, "nike_official", 10)
    assert "official" not in rules_of(ev([p], tracked, [old]))
    official = pt(days_ago=30, sale=390_000, lst=390_000)
    assert "official" not in rules_of(ev([official], tracked, [fresh]))


def test_manual_capture_reference_ttl(tracked: TrackedConfig) -> None:
    kw: dict[str, Any] = {"store": "dexter", "kind": "reseller", "model": PRO4, "brand": "adidas",
                          "code": "JP6623", "size_raw": "43", "days_ago": 30}  # fmt: skip
    p = pt(sale=390_000, lst=390_000, **kw)
    assert "official" in rules_of(
        ev([p], tracked, [mkref("JP6623", 499_999, "manual_capture", 7)]), "JP6623"
    )
    assert ev([p], tracked, [mkref("JP6623", 499_999, "manual_capture", 8)]) == []


def test_color_rule_against_other_colors(tracked: TrackedConfig) -> None:
    pts = [
        pt(days_ago=30, sale=420_000, lst=500_000, code="FD8311-800", listing=1),
        pt(days_ago=30, sale=500_000, lst=500_000, code="FD8311-300", listing=2),
        pt(days_ago=30, sale=500_000, lst=500_000, code="FD8311-100", listing=3),
    ]
    assert rules_of(ev(pts, tracked)) == ["color"]  # -16 % vs otros colores; sin historia de baja
    pts[0] = pt(days_ago=30, sale=440_000, lst=500_000, code="FD8311-800", listing=1)
    assert ev(pts, tracked) == []  # -12 %


def test_color_rule_ignores_other_stores_resellers(tracked: TrackedConfig) -> None:
    pts = [
        pt(days_ago=30, sale=420_000, lst=420_000, store="dexter", kind="reseller", listing=1),
        # otro color, pero en otro revendedor: no cuenta
        pt(
            days_ago=30,
            sale=500_000,
            lst=500_000,
            store="moov",
            kind="reseller",
            code="FD8311-300",
            listing=2,
        ),  # fmt: skip
    ]
    assert ev(pts, tracked) == []


def test_inflated_flag(tracked: TrackedConfig) -> None:
    pts = [
        pt(days_ago=10, sale=400_000, lst=400_000),
        pt(days_ago=5, sale=600_000, lst=600_000),  # sube la lista
        pt(days_ago=1, sale=400_000, lst=600_000),  # "-33 %"
    ]
    (h,) = ev(pts, tracked)
    assert "cold_start" in h.rules and h.flags == ["inflated"]


def test_generation_flag(tracked: TrackedConfig) -> None:
    kw: dict[str, Any] = {"store": "dexter", "kind": "reseller", "model": PRO4, "brand": "adidas",
                          "code": "JP6623", "size_raw": "43", "lst": 500_000}  # fmt: skip
    pts = [
        pt(days_ago=40, sale=500_000, **kw),
        pt(
            days_ago=20,
            sale=500_000,
            listing=7,
            code="KR0000",
            model=PRO5,
            brand="adidas",
            store="dexter",
            kind="reseller",
            size_raw="43",
        ),  # fmt: skip
        pt(days_ago=1, sale=390_000, **kw),
    ]
    h = next(h for h in ev(pts, tracked) if h.code == "JP6623")
    assert f"generation:{PRO5}" in h.flags and "median" in h.rules


def test_exclude_colors_by_code_and_text(tracked: TrackedConfig) -> None:
    alpha = tracked.model_named(ALPHA)
    cfg = tracked.model_copy(
        update={"models": [
            alpha.model_copy(update={"exclude_colors": ["naranja"]}) if m.name == ALPHA else m
            for m in tracked.models
        ]}
    )  # fmt: skip
    p = pt(days_ago=1, sale=344_499, lst=529_999, color="Naranja láser/Limón")
    res = evaluate([p], [], tracked=cfg, rules=RULES, now=NOW)
    assert res.hits == [] and "exclude_colors" in res.excluded[0]
    cfg.models[[m.name for m in cfg.models].index(ALPHA)] = alpha.model_copy(
        update={"exclude_colors": ["fd8311-800"]}
    )
    assert evaluate([p], [], tracked=cfg, rules=RULES, now=NOW).hits == []


# ---------------- agrupación y antispam ----------------


DABRA_IDS = {"dexter": 101, "stockcenter": 102, "moov": 103}


def _dabra(store: str, sale: int, size: str = "10.5") -> RulePoint:
    return pt(
        days_ago=1,
        sale=sale,
        lst=500_000,
        store=store,
        kind="reseller",
        model=PRO4,
        brand="adidas",
        code="JP6623",
        size_us=size,
        size_raw={"10.5": "43", "11": "44"}.get(size, size),
        listing=DABRA_IDS[store],
    )


def test_dabra_same_price_is_one_entry(tracked: TrackedConfig) -> None:
    ref = [mkref("JP6623", 499_999, "manual_capture", 1)]
    hits = ev([_dabra("dexter", 340_000), _dabra("stockcenter", 340_000), _dabra("moov", 345_000)],
              tracked, ref)  # fmt: skip
    (entry,) = A.entries(hits)
    assert [h.store for h in entry] == ["dexter", "stockcenter"]  # moov está más caro
    alert = A.to_alert(entry, NOW)
    assert [s["store"] for s in alert.stores] == ["dexter", "stockcenter"]
    assert alert.reference_source == "manual_capture"


def _alert(sale: int, *, closed: datetime | None = None, key: str = "k") -> AlertRow:
    return AlertRow(created_at=NOW - timedelta(days=1), akey=key, model_name=ALPHA, size_us="10.5",
                    style_code="FD8311-800", color_name=None, rules=["cold_start"], flags=[],
                    sale_price=sale * 100, list_price=500_000_00, reference_price=None,
                    reference_source=None, price_since=NOW, stores=[], closed_at=closed,
                    id=1)  # fmt: skip


def _hit(sale: int) -> list[list[Hit]]:
    h = Hit(model=ALPHA, brand="nike", size_us="10.5", size_raw="10.5", store="nike",
            store_kind="official_brand", url="u", code="FD8311-800", color=None, sale=sale * 100,
            list_price=500_000_00, since=NOW, since_first=False, history_days=1,
            rules=["cold_start"])  # fmt: skip
    return [[h]]


KEY = f"{ALPHA}|10.5|FD8311-800"


def test_antispam_same_price_is_not_repeated() -> None:
    p = A.plan(_hit(340_000), [_alert(340_000, key=KEY)], fresh_keys={KEY},
               cfg=RULES.antispam, now=NOW)  # fmt: skip
    assert (len(p.new), len(p.kept), len(p.close)) == (0, 1, 0)
    # baja menos del 3 %: tampoco
    p = A.plan(_hit(335_000), [_alert(340_000, key=KEY)], fresh_keys={KEY},
               cfg=RULES.antispam, now=NOW)  # fmt: skip
    assert p.new == []


def test_antispam_further_drop_replaces() -> None:
    p = A.plan(_hit(320_000), [_alert(340_000, key=KEY)], fresh_keys={KEY},
               cfg=RULES.antispam, now=NOW)  # fmt: skip
    assert [a.sale_price for a in p.new] == [320_000_00] and len(p.close) == 1


def test_antispam_closes_when_fresh_and_not_a_hit_and_cooldown() -> None:
    p = A.plan([], [_alert(340_000, key=KEY)], fresh_keys={KEY}, cfg=RULES.antispam, now=NOW)
    assert len(p.close) == 1
    # sin datos frescos (Nike no corrió): queda abierta
    p = A.plan([], [_alert(340_000, key=KEY)], fresh_keys=set(), cfg=RULES.antispam, now=NOW)
    assert p.close == []
    # cerrada hace 10 h: cooldown de 72 h
    closed = _alert(340_000, key=KEY, closed=NOW - timedelta(hours=10))
    p = A.plan(_hit(340_000), [closed], fresh_keys={KEY}, cfg=RULES.antispam, now=NOW)
    assert p.new == [] and p.suppressed == [KEY]
    closed = _alert(340_000, key=KEY, closed=NOW - timedelta(hours=80))
    p = A.plan(_hit(340_000), [closed], fresh_keys={KEY}, cfg=RULES.antispam, now=NOW)
    assert len(p.new) == 1


# ---------------- texto ----------------


def test_message_format(tracked: TrackedConfig, stores: StoresConfig) -> None:
    ref = [mkref("JP6623", 499_999, "manual_capture", 2)]
    hits = ev([_dabra("dexter", 340_000), _dabra("stockcenter", 340_000),
               _dabra("dexter", 340_000, size="11")], tracked, ref)  # fmt: skip
    rows = [A.to_alert(g, NOW) for g in A.entries(hits)]
    (msg,) = A.messages(rows, stores=stores, promos=BankPromosConfig(), today=NOW.date(), test=True)
    assert msg == "\n".join(
        [
            "[PRUEBA] 🏷️ Adios Pro 4 · US 10.5 · $340.000 (-32%) en Naranja · Dexter / Stock Center",
            "",
            "• JP6623 · Naranja · US 10.5 (etiqueta 43)",  # el 44 no es mi talle de adidas
            "  $340.000 (lista $500.000, -32%)",
            "  Por qué: 32% abajo de lista; 32% abajo del precio oficial ($499.999)",
            "  Oficial: $499.999 (adidas.com.ar (captura), hace 2 d)",
            "  Mín. desde 16/12: $340.000 · a este precio desde el 16/12 (primer dato)",
            "  Dexter: https://dexter.test/JP6623",
            "  Stock Center: https://stockcenter.test/JP6623",
        ]
    )
    (row,) = rows
    assert row.rules == ["cold_start", "official"]  # los nombres técnicos quedan en la tabla


def test_message_merges_sizes_with_same_offer(tracked: TrackedConfig, stores: StoresConfig) -> None:
    pts = [
        pt(days_ago=1, sale=344_499, lst=529_999, listing=1, size_us="10.5",
           color="Naranja láser/Limón pulso"),
        pt(days_ago=1, sale=344_499, lst=529_999, listing=1, size_us="11",
           color="Naranja láser/Limón pulso"),
    ]  # fmt: skip
    hits = ev(pts, tracked)
    rows = [A.to_alert(g, NOW) for g in A.entries(hits)]
    assert len(rows) == 2  # el antispam sigue siendo por talle
    (msg,) = A.messages(rows, stores=stores, promos=BankPromosConfig(), today=NOW.date())
    # el formato pedido el 20/12 (con datos sintéticos: un solo color, sin "otros colores")
    assert msg == "\n".join(
        [
            "🏷️ Nike Alphafly 3 · US 10.5 / 11 · $344.499 (-35%) en Naranja láser · Nike Argentina",
            "",
            "• FD8311-800 · Naranja láser/Limón pulso",
            "  $344.499 (lista $529.999, -35%)",
            "  Por qué: 35% abajo de lista",
            "  Mín. desde 16/12: $344.499 · a este precio desde el 16/12 (primer dato)",
            "  https://nike.test/FD8311-800",
        ]
    )


# ---------------- promos bancarias ----------------


def _promos(**kw: Any) -> BankPromosConfig:
    promo = {"store": "dexter", "bank": "Banco X", "card": "visa", "days": ["jue"], "pct": 0.25,
             "cap": 20000, "installments": 6, "valid_from": "2026-12-01",
             "valid_to": "2026-12-31"} | kw  # fmt: skip
    return BankPromosConfig.model_validate(
        {"my_cards": [{"bank": "Banco X", "card": "visa"}], "promos": [promo]}
    )


def test_bank_promo_applies_only_to_my_cards_and_days() -> None:
    thu = date(2026, 12, 17)  # jueves
    eff = best_effective(_promos(), "dexter", 60_000_00, thu)
    assert eff is not None and eff.price == 45_000_00  # 25 %, bajo el tope de $20.000
    eff = best_effective(_promos(), "dexter", 340_000_00, thu)
    assert eff is not None and eff.price == 320_000_00  # tope: $20.000
    assert "$320.000 con Banco X visa (25 % jue, tope $20.000, 6 cuotas s/i)" in eff.describe()
    assert best_effective(_promos(), "dexter", 340_000_00, thu + timedelta(days=1)) is None
    assert best_effective(_promos(), "moov", 340_000_00, thu) is None
    assert best_effective(_promos(card="amex"), "dexter", 340_000_00, thu) is None
    assert best_effective(_promos(valid_to="2026-12-16"), "dexter", 340_000_00, thu) is None


def test_bank_promo_shown_in_message(tracked: TrackedConfig, stores: StoresConfig) -> None:
    ref = [mkref("JP6623", 499_999, "manual_capture", 0)]
    rows = [A.to_alert(g, NOW) for g in A.entries(ev([_dabra("dexter", 340_000)],
                                                       tracked, ref))]  # fmt: skip
    (msg,) = A.messages(rows, stores=stores, promos=_promos(), today=date(2026, 12, 17))
    assert "  💳 Dexter: $320.000 con Banco X visa" in msg


def test_real_config_files_load() -> None:
    assert load_rules().cold_start.min_discount == 0.30
    promos = load_bank_promos()
    assert promos.promos == [] and promos.my_cards == []


def test_adidas_urls_in_tracked(tracked: TrackedConfig) -> None:
    urls = {m.name: m.adidas_url for m in tracked.models if m.brand == "adidas"}
    assert urls[PRO4] and urls["adidas Adizero Evo SL"]
    assert urls[PRO5] is None


# ---------------- empujones de adidas ----------------


def _nudge(points: list[RulePoint], captures: dict[str, datetime], tracked: TrackedConfig,
           event: EventWindow | None = None, notified: str | None = None,
           urls: dict[str, str] | None = None) -> N.Nudge:  # fmt: skip
    return N.collect(points, captures, urls or {}, tracked=tracked, rules=RULES, event=event,
                     event_notified=notified, now=NOW)  # fmt: skip


PRO4_URL = "https://www.adidas.com.ar/zapatillas-adizero-adios-pro-4/JP6623.html"


def _pro5_drop() -> RulePoint:
    return pt(days_ago=1, sale=400_000, lst=550_000, store="dexter", kind="reseller", model=PRO5,
              brand="adidas", code="KR0000", size_raw="43", listing=50)  # fmt: skip


def test_nudge_only_models_with_url_and_stale_capture(tracked: TrackedConfig) -> None:
    pts = [_dabra("dexter", 500_000), _pro5_drop()]
    # Pro 5 sin adidas_url ni captura: no hay empujón (va al issue de estado)
    assert not _nudge(pts, {PRO4: NOW - timedelta(days=2)}, tracked)
    # Pro 4 con captura vigente: tampoco
    assert not _nudge(pts, {PRO4: NOW - timedelta(days=6)}, tracked)
    n = _nudge(pts, {PRO4: NOW - timedelta(days=9)}, tracked)
    assert n.reasons == {PRO4: ["captura vencida (hace 9 d)"]} and n.urls[PRO4] == PRO4_URL
    assert PRO4_URL in N.format_nudge(n, tracked)


def test_nudge_url_from_capture_and_reseller_drop(tracked: TrackedConfig) -> None:
    """Pro 5 sin adidas_url, pero ya capturado una vez: la URL de la captura sirve."""
    url = "https://www.adidas.com.ar/zapatillas-adizero-adios-pro-5/KR0000.html"
    n = _nudge([_pro5_drop()], {PRO5: NOW - timedelta(days=8)}, tracked, urls={PRO5: url})
    assert n.reasons[PRO5] == [
        "captura vencida (hace 8 d)",
        "baja en revendedor: dexter $400.000 (-27%)",
    ]
    assert n.urls[PRO5] == url


def test_nudge_never_captured_with_url_only_if_on_sale(tracked: TrackedConfig) -> None:
    assert not _nudge([], {}, tracked)  # Evo SL tiene URL pero no aparece en ninguna tienda
    evo = pt(days_ago=1, sale=279_999, lst=279_999, store="dexter", kind="reseller",
             model="adidas Adizero Evo SL", brand="adidas", code="JR1912", size_raw="43",
             listing=60)  # fmt: skip
    n = _nudge([evo], {}, tracked)
    assert n.reasons == {"adidas Adizero Evo SL": ["nunca se capturó"]}


def test_nudge_event_start(tracked: TrackedConfig) -> None:
    hot = EventWindow(name="Hot Sale", start=date(2026, 12, 16), end=date(2026, 12, 18))
    pts = [_dabra("dexter", 500_000)]
    n = _nudge(pts, {PRO4: NOW - timedelta(days=2)}, tracked, hot)  # capturado antes del evento
    assert n.event == "Hot Sale" and n.reasons == {
        PRO4: ["no se capturó desde que empezó Hot Sale"]
    }
    assert not _nudge(pts, {PRO4: NOW}, tracked, hot, notified="Hot Sale")


def test_nudge_frequency() -> None:
    n = N.Nudge(reasons={PRO4: ["x"]})
    early = datetime(2026, 12, 17, 11, 0, tzinfo=UTC)  # 08:00 en Córdoba
    assert not N.due(n, last_sent=None, event=None, rules=RULES, now=early)
    assert N.due(n, last_sent=None, event=None, rules=RULES, now=NOW)
    today = (NOW - timedelta(hours=2)).isoformat()
    assert not N.due(n, last_sent=today, event=None, rules=RULES, now=NOW)
    yesterday = (NOW - timedelta(days=1)).isoformat()
    assert N.due(n, last_sent=yesterday, event=None, rules=RULES, now=NOW)
    ev_ = EventWindow(name="CyberMonday", start=date(2026, 12, 17), end=date(2026, 12, 18))
    assert not N.due(n, last_sent=today, event=ev_, rules=RULES, now=NOW)
    assert N.due(n, last_sent=(NOW - timedelta(hours=7)).isoformat(), event=ev_, rules=RULES,
                 now=NOW)  # fmt: skip
    assert not N.due(N.Nudge(), last_sent=None, event=None, rules=RULES, now=NOW)


# ---------------- orquestación (run_offers) ----------------


class FakeTelegram:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[str] = []
        self.fail = fail

    def send(self, text: str) -> None:
        from running_deals.notify.telegram import TelegramError

        if self.fail:
            raise TelegramError("sendMessage: HTTP 500")
        self.sent.append(text)


@pytest.fixture
def offers_st(storage: SqliteStorage, monkeypatch: pytest.MonkeyPatch) -> SqliteStorage:
    points = [pt(days_ago=1, sale=344_499, lst=529_999, size_us="10.5", listing=1),
              pt(days_ago=1, sale=344_499, lst=529_999, size_us="11", listing=1)]  # fmt: skip
    monkeypatch.setattr(storage, "rule_points", lambda: points)
    monkeypatch.setattr(storage, "reference_rows", lambda: [])
    monkeypatch.setattr(storage, "last_capture_by_model", lambda: {})
    return storage


@pytest.fixture
def ctx(tracked: TrackedConfig, stores: StoresConfig) -> OffersContext:
    return OffersContext(tracked=tracked, rules=RULES, promos=BankPromosConfig(), stores=stores)


def test_run_offers_disabled_stores_without_sending(offers_st: SqliteStorage,
                                                    ctx: OffersContext) -> None:  # fmt: skip
    tg = FakeTelegram()
    res = run_offers(offers_st, ctx, now=NOW, event=None, client=tg, enabled=False)  # type: ignore[arg-type]
    assert (res.new, res.sent, tg.sent) == (2, 0, [])
    assert all(a.sent_at is None for a in offers_st.alerts())
    # al activar el envío, las abiertas que nunca salieron se mandan una vez (decidido el 20/12)
    res = run_offers(offers_st, ctx, now=NOW + timedelta(minutes=15), event=None, client=tg,  # type: ignore[arg-type]
                     enabled=True)  # fmt: skip
    assert (res.new, res.kept, res.sent, len(tg.sent)) == (0, 2, 2, 1)
    assert all(a.sent_at is not None for a in offers_st.alerts())
    res = run_offers(offers_st, ctx, now=NOW + timedelta(minutes=30), event=None, client=tg,  # type: ignore[arg-type]
                     enabled=True)  # fmt: skip
    assert (res.sent, len(tg.sent)) == (0, 1)


def test_run_offers_enabled_sends_one_message_per_model(offers_st: SqliteStorage,
                                                        ctx: OffersContext) -> None:  # fmt: skip
    tg = FakeTelegram()
    res = run_offers(offers_st, ctx, now=NOW, event=None, client=tg, enabled=True)  # type: ignore[arg-type]
    assert res.sent == 2 and len(tg.sent) == 1 + 0  # sin empujón: no hay modelos adidas a la venta
    assert "US 10.5 / 11" in tg.sent[0] and not tg.sent[0].startswith("[PRUEBA]")
    assert all(a.sent_at == NOW for a in offers_st.alerts())


def test_run_offers_telegram_error_is_reported(
    offers_st: SqliteStorage, ctx: OffersContext
) -> None:
    res = run_offers(offers_st, ctx, now=NOW, event=None, client=FakeTelegram(fail=True),  # type: ignore[arg-type]
                     enabled=True)  # fmt: skip
    assert res.errors and "HTTP 500" in res.errors[0]
    assert all(a.sent_at is None for a in offers_st.alerts())


def test_run_offers_dry_run_writes_nothing(offers_st: SqliteStorage, ctx: OffersContext) -> None:
    res = run_offers(offers_st, ctx, now=NOW, event=None, client=None, enabled=True, dry_run=True)
    assert res.new == 2 and len(res.messages) == 1 and offers_st.alerts() == []


def test_send_test_messages_have_prefix(offers_st: SqliteStorage, ctx: OffersContext) -> None:
    (msg,) = preview_messages(offers_st, ctx, now=NOW, code="fd8311-800")
    assert msg.startswith("[PRUEBA] 🏷️ Nike Alphafly 3 · US 10.5 / 11 · $344.499 (-35%) en Naranja")
    assert preview_messages(offers_st, ctx, now=NOW, code="XX0000-000") == []
    assert offers_st.alerts() == []


def test_run_offers_sends_nudge_once_a_day(storage: SqliteStorage, ctx: OffersContext,
                                           monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setattr(storage, "rule_points", lambda: [_dabra("dexter", 500_000)])
    monkeypatch.setattr(storage, "reference_rows", lambda: [])
    monkeypatch.setattr(storage, "last_capture_by_model", lambda: {})
    tg = FakeTelegram()
    res = run_offers(storage, ctx, now=NOW, event=None, client=tg, enabled=True)  # type: ignore[arg-type]
    assert res.nudge == "sent" and tg.sent[0].startswith("📸 Empujón")
    res = run_offers(storage, ctx, now=NOW + timedelta(hours=1), event=None, client=tg,  # type: ignore[arg-type]
                     enabled=True)  # fmt: skip
    assert res.nudge is None and len(tg.sent) == 1


# ---------------- tick y SQLite ----------------


def test_offers_run_only_in_cloud_tick_and_errors_do_not_stop_it(
    tmp_path: Any, storage: SqliteStorage, tracked: TrackedConfig, stores: StoresConfig, sizes: Any
) -> None:
    import asyncio

    from running_deals.config import load_schedule
    from running_deals.offers.run import OffersResult
    from running_deals.scheduler import Schedule
    from running_deals.tick import run_tick
    from tests.test_runner import _runner
    from tests.test_scheduler import _cloud_transports

    calls: list[datetime] = []

    def hook(now: datetime, event: EventWindow | None) -> OffersResult:
        calls.append(now)
        return OffersResult(new=1)

    r = _runner(tmp_path, storage, tracked, stores, sizes, _cloud_transports())
    r.runnable_stores = lambda *a, **kw: []  # type: ignore[method-assign]
    sched = Schedule(load_schedule())
    res = asyncio.run(run_tick(r, storage, sched, where="local", now=NOW, offers=hook))
    assert calls == [] and res.offers is None
    res = asyncio.run(run_tick(r, storage, sched, where="cloud", now=NOW, offers=hook))
    assert calls == [NOW] and res.did_something and not res.failed
    assert res.to_status()["offers"]["new"] == 1  # type: ignore[index]

    def boom(now: datetime, event: EventWindow | None) -> OffersResult:
        raise RuntimeError("x")

    res = asyncio.run(run_tick(r, storage, sched, where="cloud", now=NOW, offers=boom))
    assert res.failed and res.offers_error == "RuntimeError: x"


def test_sqlite_v4_replaces_unused_old_alerts_table(tmp_path: Any) -> None:
    import sqlite3

    from running_deals.storage.sqlite import SCHEMA_VERSION

    path = tmp_path / "v4.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(
        """CREATE TABLE listings (id INTEGER PRIMARY KEY, store_id INTEGER NOT NULL,
             model_id INTEGER, url TEXT NOT NULL, store_product_id TEXT NOT NULL, style_code TEXT,
             title TEXT NOT NULL, brand TEXT, status TEXT NOT NULL, suggested_model TEXT,
             color_name TEXT, suggested_new_model TEXT, unmapped_reason TEXT,
             first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
             UNIQUE (store_id, store_product_id));
           CREATE TABLE alerts (id INTEGER PRIMARY KEY, ts TEXT NOT NULL,
             listing_id INTEGER NOT NULL, size_us TEXT, rule TEXT NOT NULL,
             price INTEGER NOT NULL, reference_price INTEGER, reference_source TEXT,
             sent INTEGER NOT NULL DEFAULT 0);
           PRAGMA user_version = 4;"""
    )
    conn.close()
    st = SqliteStorage(path)
    st.init_schema()
    cols = {r[1] for r in st.conn.execute("PRAGMA table_info(alerts)")}
    assert {"akey", "stores", "details", "closed_at"} <= cols and "listing_id" not in cols
    assert st.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    st.close()


def test_message_with_long_history_and_plain_reasons(
    tracked: TrackedConfig, stores: StoresConfig
) -> None:
    pts = [
        pt(days_ago=120, sale=500_000, lst=500_000, listing=1),
        pt(days_ago=30, sale=450_000, lst=500_000, listing=1),
        pt(days_ago=2, sale=340_000, lst=500_000, listing=1),
        pt(days_ago=120, sale=500_000, lst=500_000, listing=2, code="FD8311-300"),
    ]
    hits = ev(pts, tracked)
    (row,) = [A.to_alert(g, NOW) for g in A.entries(hits)]
    assert row.rules == ["historical_min", "median", "color"]
    (msg,) = A.messages([row], stores=stores, promos=BankPromosConfig(), today=NOW.date())
    # mediana ponderada de 60 días: 30 d a $500.000 y 28 d a $450.000 -> $450.000
    assert "  Por qué: 32% abajo de lista; los otros colores siguen a $500.000; 24% abajo de su " \
        "precio habitual de los últimos 60 días ($450.000); el precio más bajo en 90 días " \
        "(el mínimo anterior era $450.000)" in msg  # fmt: skip
    assert "  Mín. 90 d: $340.000 · a este precio desde el 15/12\n" in msg
