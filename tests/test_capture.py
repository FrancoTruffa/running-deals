"""Captura asistida de adidas: whitelist/privacidad, parseo y procesamiento de manual_captures.

Payloads sintéticos con la forma que arma `userscripts/src/extract.js`. Los reales (golden)
llegan con los fixtures de adidas.com.ar.
"""

from __future__ import annotations

import copy
import gzip
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from running_deals.capture.parse import (
    MY_SIZE_ABSENT,
    MY_SIZE_IN_STOCK,
    MY_SIZE_NOT_VISIBLE,
    MY_SIZE_OUT,
    NO_SIZES,
    CaptureRejected,
    parse_capture,
)
from running_deals.capture.payload import CapturePayload, personal_data_reason
from running_deals.capture.process import process_pending
from running_deals.config import StoresConfig, TrackedConfig
from running_deals.domain import ListingStatus, SizeSystem
from running_deals.sizing import SizeNormalizer
from running_deals.storage.raw import RawStore
from running_deals.storage.sql import SqlStorage
from tests.test_storage import _open as open_test_storage
from tests.test_storage import needs_pg

T0 = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
URL = "https://www.adidas.com.ar/zapatillas-adizero-adios-pro-4/JP6623.html"
MODEL = "adidas Adizero Adios Pro 4"


def payload(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "url": URL,
        "style_code": "JP6623",
        "title": "Zapatillas Adizero Adios Pro 4 | adidas Argentina",
        "script_version": "0.1.0",
        "captured_at": "2026-12-16T15:00:00.000Z",
        "jsonld": [
            {
                "@type": "Product",
                "sku": "JP6623",
                "name": "Zapatillas Adizero Adios Pro 4",
                "brand": {"@type": "Brand", "name": "adidas"},
                "offers": {
                    "@type": "Offer",
                    "price": "349999",
                    "priceCurrency": "ARS",
                    "availability": "https://schema.org/InStock",
                },
            }
        ],
        "dom": {
            "sale_text": "$349.999",
            "list_text": "$499.999",
            "sizes": [
                {"label": "42", "disabled": False},
                {"label": "43", "disabled": False},
                {"label": "43 1/3", "disabled": True},
                {"label": "44", "disabled": True},
            ],
        },
    }
    base.update(over)
    return base


def parse(p: dict[str, Any], tracked: TrackedConfig, sizes: SizeNormalizer) -> Any:
    return parse_capture(
        CapturePayload.model_validate(p),
        tracked=tracked,
        normalizer=sizes,
        size_system=SizeSystem.AR,
        ts=T0,
    )


# ---------------- whitelist y datos personales ----------------


@pytest.mark.parametrize(
    "inject",
    [
        lambda p: p["dom"].update({"sale_text": "juan.perez@example.com"}),
        lambda p: p.update({"customer": {"id": "C123"}}),
        lambda p: p.update({"embedded": {"code": "JP6623", "cartItems": 2}}),
        lambda p: p["jsonld"].append({"@type": "Person", "email": "x"}),
        lambda p: p["jsonld"][0].update({"wishlist": True}),
    ],
)
def test_personal_data_is_detected(inject: Any) -> None:
    p = payload()
    inject(p)
    reason = personal_data_reason(p)
    assert reason is not None
    assert "juan" not in reason and "C123" not in reason  # el motivo nunca trae el valor


def test_clean_payload_has_no_personal_data() -> None:
    assert personal_data_reason(payload()) is None


@pytest.mark.parametrize(
    "bad",
    [
        {"extra": 1},  # clave desconocida arriba
        {"embedded": {"code": "JP6623", "nombre": "x"}},  # clave desconocida en embedded
        {"jsonld": [{"@type": "Person", "name": "x"}]},  # nodo que no es Product
        {"dom": {"sizes": [{"label": "43", "disabled": False, "data": 1}]}},
    ],
)
def test_whitelist_forbids_unknown_keys(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        CapturePayload.model_validate(payload(**bad))


def test_filtered_payload_roundtrips() -> None:
    p = CapturePayload.model_validate(payload())
    again = CapturePayload.model_validate(p.filtered())
    assert again == p
    assert p.filtered()["jsonld"][0]["@type"] == "Product"


# ---------------- parseo ----------------


def test_parse_prices_sizes_and_mapping(tracked: TrackedConfig, sizes: SizeNormalizer) -> None:
    r = parse(payload(), tracked, sizes)
    assert (r.sale_price, r.list_price) == (349_999_00, 499_999_00)
    assert r.listing.model_name == MODEL and r.listing.status is ListingStatus.MAPPED
    got = {s.size.size_raw: (s.size.size_us, s.in_stock) for s in r.snapshots}
    assert got == {
        "42": (None, True),
        "43": (Decimal("10.5"), True),
        "43 1/3": (None, False),
        "44": (None, False),
    }
    assert r.my_size == MY_SIZE_IN_STOCK
    assert any("43 1/3" in i for i in r.issues)  # formato no comparable -> reporte


def test_parse_prefixed_labels_and_my_size_out(
    tracked: TrackedConfig, sizes: SizeNormalizer
) -> None:
    p = payload()
    p["dom"]["sizes"] = [{"label": "UK 10", "disabled": True}, {"label": "UK 9", "disabled": False}]
    r = parse(p, tracked, sizes)
    (mine,) = [s for s in r.snapshots if s.size.size_us is not None]
    assert (mine.size.size_system, mine.size.size_raw, mine.in_stock) == (
        SizeSystem.UK,
        "10",
        False,
    )
    assert r.my_size == MY_SIZE_OUT


def test_parse_without_sizes(tracked: TrackedConfig, sizes: SizeNormalizer) -> None:
    p = payload()
    p["dom"]["sizes"] = []
    r = parse(p, tracked, sizes)
    (only,) = r.snapshots
    assert (only.size.size_raw, only.size.size_us, only.in_stock) == (NO_SIZES, None, True)
    assert r.my_size == MY_SIZE_NOT_VISIBLE


def test_parse_embedded_list_price_and_size_fallback(
    tracked: TrackedConfig, sizes: SizeNormalizer
) -> None:
    p = payload(
        embedded={
            "code": "JP6623",
            "sale_price": 349999,
            "list_price": 519999,
            "currency": "ARS",
            "gender": "Hombre",
            "sizes": [{"label": "43", "available": False}, {"label": "44", "available": True}],
        }
    )
    r = parse(p, tracked, sizes)
    assert r.list_price == 519_999_00  # la lista del embebido gana al tachado visible
    assert r.my_size == MY_SIZE_IN_STOCK  # el DOM trae la disponibilidad: gana
    p["dom"]["sizes"] = []
    assert parse(p, tracked, sizes).my_size == MY_SIZE_OUT  # sin DOM: talles del embebido


def test_parse_embedded_sizes_without_availability_use_product_offer(
    tracked: TrackedConfig, sizes: SizeNormalizer
) -> None:
    p = payload(embedded={"code": "JP6623", "sizes": [{"label": "43 (UK 10)"}]})
    p["dom"]["sizes"] = []
    r = parse(p, tracked, sizes)
    assert r.my_size == MY_SIZE_IN_STOCK  # offer InStock


@pytest.mark.parametrize(
    ("label", "size_us", "issue"),
    [
        ("43 (UK 10)", Decimal("10.5"), False),
        ("43.5 (UK 10.5)", None, False),
        ("43 (UK 10.5)", None, True),  # AR coincide, UK no: ambiguo
        ("42.5 (UK 10)", None, True),  # UK coincide, AR no
        ("43 1/3 (UK 10)", None, True),  # formato no comparable
    ],
)
def test_parse_combined_labels(
    tracked: TrackedConfig, sizes: SizeNormalizer, label: str, size_us: Any, issue: bool
) -> None:
    p = payload()
    p["dom"]["sizes"] = [{"label": label, "disabled": False}]
    r = parse(p, tracked, sizes)
    (snap,) = r.snapshots
    assert (snap.size.size_raw, snap.size.size_us) == (label.split(" (")[0], size_us)
    assert bool(r.issues) is issue


@pytest.mark.parametrize("gender", ["W", "K", "Mujer"])
def test_parse_not_mens_gender(tracked: TrackedConfig, sizes: SizeNormalizer, gender: str) -> None:
    p = payload(embedded={"code": "JP6623", "gender": gender})
    assert parse(p, tracked, sizes).my_size == MY_SIZE_ABSENT


def test_parse_women_sizes_not_mine(tracked: TrackedConfig, sizes: SizeNormalizer) -> None:
    p = payload(embedded={"gender": "Mujer", "sizes": [{"label": "43", "available": True}]})
    r = parse(p, tracked, sizes)
    assert r.my_size == MY_SIZE_ABSENT


def test_parse_list_defaults_to_sale(tracked: TrackedConfig, sizes: SizeNormalizer) -> None:
    p = payload()
    p["dom"]["list_text"] = None
    assert parse(p, tracked, sizes).list_price == 349_999_00


def test_parse_unmapped_code_gets_suggestion(tracked: TrackedConfig, sizes: SizeNormalizer) -> None:
    url = "https://www.adidas.com.ar/zapatillas-adizero-adios-pro-4/ZZ9999.html"
    p = payload(url=url, style_code="ZZ9999")
    p["jsonld"][0]["sku"] = "ZZ9999"
    r = parse(p, tracked, sizes)
    assert r.listing.status is ListingStatus.UNMAPPED
    assert r.listing.suggested_model == MODEL


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (lambda p: p["jsonld"][0].update({"sku": "KH7343"}), "distinto"),
        (lambda p: p.update({"style_code": "KH7343"}), "distinto"),
        (lambda p: p.update({"url": "https://www.adidas.com.ar/x"}), "no es una página"),
        (
            lambda p: (
                p["jsonld"][0]["offers"].update({"price": None}),
                p["dom"].update({"sale_text": None}),
            ),
            "sin precio",
        ),
        (lambda p: p["jsonld"][0]["offers"].update({"priceCurrency": "USD"}), "moneda"),
        (
            lambda p: p.update(
                {"title": "Unfortunately we are unable to give you access to our site"}
            ),
            "bloqueo",
        ),
    ],
)
def test_parse_rejects(
    tracked: TrackedConfig, sizes: SizeNormalizer, change: Any, match: str
) -> None:
    p = payload()
    change(p)
    with pytest.raises(CaptureRejected, match=match):
        parse(p, tracked, sizes)


# ---------------- procesamiento (manual_captures -> snapshots) ----------------


class Env:
    def __init__(
        self,
        storage: SqlStorage,
        tmp: Path,
        tracked: TrackedConfig,
        stores: StoresConfig,
        sizes: SizeNormalizer,
    ) -> None:
        self.st = storage
        self.raw = RawStore(tmp / "raw", ref_prefix="file:")
        self.tracked, self.stores, self.sizes = tracked, stores, sizes

    def add(
        self, p: dict[str, Any] | None = None, ts: datetime = T0, version: str = "0.1.0"
    ) -> int:
        p = p if p is not None else payload()
        return self.st.insert_capture(
            p.get("url", URL), p.get("style_code", "JP6623"), p, version, ts
        )

    def process(self, now: datetime = T0) -> Any:
        return process_pending(
            self.st, self.raw, tracked=self.tracked, stores=self.stores, sizes=self.sizes, now=now
        )

    def row(self, cid: int) -> Any:
        return next(c for c in self.st.captures(limit=100) if c.id == cid)


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=needs_pg)])
def env(
    request: Any,
    tmp_path: Path,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
) -> Iterator[Env]:
    storage = open_test_storage(request.param, tracked, stores)
    yield Env(storage, tmp_path, tracked, stores, sizes)
    storage.close()


def test_process_valid_capture(env: Env) -> None:
    cid = env.add()
    batch = env.process()
    assert batch.counts == {"processed": 1} and batch.n_snapshots == 4
    row = env.row(cid)
    assert (row.status, row.payload, row.my_size, row.model_name) == (
        "processed",
        None,
        MY_SIZE_IN_STOCK,
        MODEL,
    )
    assert row.raw_ref and row.raw_ref.startswith("file:adidas_manual/")
    # el raw es exactamente el payload validado y filtrado
    (raw_file,) = (env.raw.root / "adidas_manual").rglob("*.json.gz")
    saved = json.loads(gzip.decompress(raw_file.read_bytes()))
    assert saved == CapturePayload.model_validate(payload()).filtered()
    hist = env.st.history(MODEL, size_us="10.5")
    assert [(h.store, h.sale_price, h.in_stock) for h in hist] == [
        ("adidas_manual", 349_999_00, True)
    ]
    sources = {r["source"] for r in env.st._all("SELECT source FROM price_snapshots")}
    assert sources == {"manual_capture"}
    (run,) = env.st.last_runs()
    assert (run.store, run.status, run.n_listings, run.n_requests) == ("adidas_manual", "ok", 1, 0)


def test_process_personal_data_is_rejected_and_erased(env: Env) -> None:
    p = payload()
    p["embedded"] = {"code": "JP6623", "customerEmail": "juan.perez@example.com"}
    cid = env.add(p)
    batch = env.process()
    assert batch.counts == {"rejected": 1}
    row = env.row(cid)
    assert row.status == "rejected" and row.payload is None
    assert row.error and "datos personales" in row.error and "juan" not in row.error
    assert not (env.raw.root).exists() or not list(env.raw.root.rglob("*"))
    assert env.raw.debug_saved == []
    assert env.st._all("SELECT * FROM price_snapshots") == []


def test_process_unknown_key_is_rejected_without_debug(env: Env) -> None:
    cid = env.add(payload(extra={"x": 1}))
    env.process()
    row = env.row(cid)
    assert row.status == "rejected" and row.payload is None
    assert row.error and "whitelist" in row.error
    assert env.raw.debug_saved == []


def test_process_blocked_page_kept_for_debug(env: Env) -> None:
    cid = env.add(payload(title="Reference Error: 18.abc"))
    env.process()
    row = env.row(cid)
    assert row.status == "rejected" and row.payload is not None
    assert len(env.raw.debug_saved) == 1


def test_process_duplicate_within_10_minutes(env: Env) -> None:
    env.add(ts=T0)
    env.process(T0)
    dup = env.add(ts=T0 + timedelta(minutes=9))
    later = env.add(ts=T0 + timedelta(minutes=21))
    batch = env.process(T0 + timedelta(minutes=22))
    assert batch.counts == {"duplicate": 1, "processed": 1}
    assert env.row(dup).status == "duplicate"
    assert env.row(later).status == "processed"
    assert env.row(later).n_snapshots == 0  # mismo precio: solo observación


def test_process_price_change_is_not_duplicate(env: Env) -> None:
    env.add(ts=T0)
    env.process(T0)
    p = payload()
    p["jsonld"][0]["offers"]["price"] = "299999"
    cid = env.add(p, ts=T0 + timedelta(minutes=2))
    env.process(T0 + timedelta(minutes=3))
    assert env.row(cid).status == "processed"
    assert env.row(cid).n_snapshots == 4


def test_process_smoke_test_and_broken_row(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    smoke = env.add(version="smoke-test")
    broken = env.add(ts=T0 + timedelta(seconds=1))
    ok = env.add(ts=T0 + timedelta(seconds=2))
    import running_deals.capture.process as proc

    real = proc.parse_capture
    calls = {"n": 0}

    def flaky(*a: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return real(*a, **kw)

    monkeypatch.setattr(proc, "parse_capture", flaky)
    batch = env.process()
    assert batch.counts == {"rejected": 1, "error": 1, "processed": 1}
    assert env.row(smoke).error == "prueba (data-api-check)"
    assert env.row(broken).status == "error" and env.row(broken).payload is not None
    assert env.row(ok).status == "processed"
    (run,) = env.st.last_runs()
    assert run.status == "partial"


def test_process_no_sizes_does_not_mark_out_of_stock(env: Env) -> None:
    env.add(ts=T0)
    env.process(T0)
    p = payload()
    p["dom"]["sizes"] = []
    p["jsonld"][0]["offers"]["price"] = "299999"
    env.add(p, ts=T0 + timedelta(hours=1))
    env.process(T0 + timedelta(hours=1))
    out = env.st._all("SELECT count(*) AS n FROM price_snapshots WHERE NOT in_stock")[0]["n"]
    assert out == 2  # los 2 que ya estaban sin stock; nada nuevo marcado sin stock


def test_process_nothing_pending(env: Env) -> None:
    batch = env.process()
    assert batch.total == 0 and batch.run_id is None
    assert env.st.last_runs() == []


def test_payload_copy_not_mutated(env: Env) -> None:
    p = payload()
    before = copy.deepcopy(p)
    env.add(p)
    env.process()
    assert p == before


def _with_colors(p: dict[str, Any], sale: int = 299999) -> dict[str, Any]:
    p["embedded"] = {
        "code": "JP6623",
        "color": "Green / Aurora Plum",
        "colors": [
            {"code": "JR7088", "color": "Cloud White / Lucid Orange", "list_price": 499999},
            {
                "code": "KJ7036",
                "color": "Cloud White / Iron",
                "sale_price": sale,
                "list_price": 499999,
            },
            {"code": "KH7343"},  # sin precio: se reporta y no se guarda
        ],
    }
    return p


def test_parse_other_colors(tracked: TrackedConfig, sizes: SizeNormalizer) -> None:
    r = parse(_with_colors(payload()), tracked, sizes)
    assert r.listing.color_name == "Green / Aurora Plum"
    assert [
        (c.listing.style_code, c.snapshot.sale_price, c.snapshot.list_price) for c in r.colors
    ] == [
        ("JR7088", 499_999_00, 499_999_00),
        ("KJ7036", 299_999_00, 499_999_00),
    ]
    assert all(
        c.snapshot.size.size_raw == "*" and c.snapshot.size.size_us is None for c in r.colors
    )
    assert any("KH7343" in i for i in r.issues)


def test_parse_other_color_with_bad_code_is_rejected_by_whitelist() -> None:
    p = payload()
    p["embedded"] = {"code": "JP6623", "colors": [{"code": "../evil"}]}
    with pytest.raises(ValidationError):
        CapturePayload.model_validate(p)


def test_process_other_colors(env: Env) -> None:
    env.add(_with_colors(payload()))
    batch = env.process()
    assert batch.counts == {"processed": 1} and batch.n_snapshots == 4 + 2
    rows = {
        r["style_code"]: r
        for r in env.st._all(
            "SELECT l.style_code, l.color_name, p.size_raw, p.sale_price, p.in_stock"
            " FROM price_snapshots p JOIN listings l ON l.id = p.listing_id WHERE p.size_raw = '*'"
        )
    }
    assert set(rows) == {"JR7088", "KJ7036"}
    assert (rows["KJ7036"]["color_name"], rows["KJ7036"]["sale_price"]) == (
        "Cloud White / Iron",
        299_999_00,
    )
    # El color propio después: sus talles no marcan el `*` como sin stock, ni al revés.
    p = payload()
    p["url"] = URL.replace("JP6623", "KJ7036")
    p["style_code"] = "KJ7036"
    p["jsonld"][0]["sku"] = "KJ7036"
    env.add(p, ts=T0 + timedelta(hours=1))
    env.process(T0 + timedelta(hours=1))
    p2 = _with_colors(payload(), sale=279999)  # otra vez la página de JP6623, KJ7036 bajó
    env.add(p2, ts=T0 + timedelta(hours=2))
    env.process(T0 + timedelta(hours=2))
    stars = env.st._all(
        "SELECT p.in_stock, p.sale_price FROM price_snapshots p JOIN listings l"
        " ON l.id = p.listing_id WHERE l.style_code = 'KJ7036' AND p.size_raw = '*' ORDER BY p.id"
    )
    assert [(bool(s["in_stock"]), s["sale_price"]) for s in stars] == [
        (True, 299_999_00),
        (True, 279_999_00),
    ]
    sized = env.st._all(
        "SELECT count(*) AS n FROM price_snapshots p JOIN listings l ON l.id = p.listing_id"
        " WHERE l.style_code = 'KJ7036' AND p.size_raw <> '*' AND NOT p.in_stock"
    )[0]["n"]
    assert sized == 2  # solo los 2 talles que la propia página mostró sin stock


@pytest.mark.parametrize(
    ("text", "cents"),
    [
        ("$ 219.999 Precio original-20%Descuento", 219_999_00),  # el badge no se mezcla
        ("Precio de venta$ 175.999", 175_999_00),
        ("ARS 499.999,50", 499_999_50),
        ("$ 97.999", 97_999_00),
        ("Precio original", None),
    ],
)
def test_price_text_from_dom(text: str, cents: int | None) -> None:
    from running_deals.capture.parse import _first_price

    assert _first_price(text) == cents
