"""Variantes excluidas, códigos desvinculados por género y `add-model`."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from running_deals import heartbeat
from running_deals.config import StoresConfig, TrackedConfig, load_schedule
from running_deals.domain import Listing, ListingStatus
from running_deals.storage.sql import SqlStorage
from running_deals.tracked_edit import add_model, infer_brand
from tests.test_capture import URL, Env, payload
from tests.test_capture import env as env  # noqa: F401 (fixture)
from tests.test_storage import _snap
from tests.test_storage import st as st  # noqa: F401 (fixture)

T0 = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
EVO = "adidas Adizero Evo SL"
WOVEN = "adidas Adizero Evo SL Woven"
ADIOS = "adidas Adizero Adios Pro 4"


def _listing(store: str, pid: str, code: str, model: str | None, **kw: Any) -> Listing:
    status = ListingStatus.MAPPED if model else ListingStatus.UNMAPPED
    return Listing(store, pid, f"https://x.test/{pid}", "t", code, "adidas", model, status, **kw)


def _status(st: SqlStorage, code: str) -> set[tuple[str | None, str, str | None]]:
    return {
        (x.listing.model_name, x.listing.status.value, x.listing.unmapped_reason)
        for x in st.listings()
        if x.listing.style_code == code
    }


# ---------------- storage: desvinculados y sync_models ----------------


def test_unlink_code_wins_over_tracked(st: SqlStorage, tracked: TrackedConfig) -> None:  # noqa: F811
    st.upsert_listing(_listing("newsport", "A", "KH7343", ADIOS), T0)
    st.upsert_listing(_listing("dexter", "B", "KH7343", ADIOS), T0)
    assert st.unlink_code("KH7343", ADIOS, "género mujer", T0) is True
    assert st.unlink_code("KH7343", ADIOS, "género mujer", T0) is False  # ya estaba
    gone = {(None, "unmapped", "género mujer")}
    assert _status(st, "KH7343") == gone
    # el collector lo sigue viendo como mapeado (está en tracked.yaml): la base no lo vincula
    st.upsert_listing(_listing("newsport", "A", "KH7343", ADIOS), T0 + timedelta(hours=1))
    st.upsert_listing(_listing("moov", "C", "KH7343", ADIOS), T0 + timedelta(hours=1))
    st.sync_models(tracked.models)
    st.map_code("KH7343", ADIOS)
    assert _status(st, "KH7343") == gone
    (u,) = st.unlinked_codes(T0 - timedelta(hours=1))
    assert (u.style_code, u.model_name, u.reason) == ("KH7343", ADIOS, "género mujer")
    assert st.unlinked_codes(T0 + timedelta(hours=1)) == []
    # una captura posterior que dice hombre lo vuelve a vincular
    assert st.relink_code("KH7343", ADIOS) is True
    assert _status(st, "KH7343") == {(ADIOS, "mapped", None)}
    assert st.relink_code("KH7343", ADIOS) is False


def test_sync_models_moves_and_drops_codes(st: SqlStorage, tracked: TrackedConfig) -> None:  # noqa: F811
    """JR4728 pasa del Evo SL al Evo SL Woven; un código que sale de tracked queda sin mapear."""
    st.upsert_listing(_listing("dexter", "A", "JR4728", EVO), T0)
    st.upsert_listing(_listing("dexter", "B", "KI9873", EVO), T0)
    st._execute(
        "UPDATE listings SET model_id = (SELECT id FROM models WHERE name = ?) WHERE id > 0",
        (EVO,),
    )
    st.sync_models(tracked.models)
    assert _status(st, "JR4728") == {(WOVEN, "mapped", None)}
    assert _status(st, "KI9873") == {(EVO, "mapped", None)}
    smaller = [
        m.model_copy(update={"style_codes": [c for c in m.style_codes if c != "KI9873"]})
        for m in tracked.models
    ]
    st.sync_models(smaller)
    assert _status(st, "KI9873") == {(None, "unmapped", None)}


def test_variant_listings_last_list_price(st: SqlStorage) -> None:  # noqa: F811
    v = _listing("newsport", "P1", "KI4763", None, suggested_new_model="adidas Adizero Evo SL EXO")
    lid = st.upsert_listing(v, T0)
    run = st.start_run("newsport", T0)
    st.insert_snapshots(lid, run, [_snap("43", list_price=250_00, sale=250_00)], T0)
    later = T0 + timedelta(hours=1)
    st.insert_snapshots(lid, run, [_snap("43", list_price=260_00, sale=260_00, ts=later)], later)
    st.upsert_listing(_listing("newsport", "P2", "JR9999", None), T0)  # sin variante: no va
    (row,) = st.variant_listings()
    assert (row.suggested_new_model, row.style_code, row.list_price, row.store) == (
        "adidas Adizero Evo SL EXO",
        "KI4763",
        260_00,
        "newsport",
    )
    # si después se ve sin variante (ej. ya se sumó el modelo), el campo se limpia
    st.upsert_listing(replace(v, suggested_new_model=None), later)
    assert st.variant_listings() == []


# ---------------- captura: red de seguridad por género ----------------


def _evo_payload(code: str, gender: str) -> dict[str, Any]:
    url = f"https://www.adidas.com.ar/zapatillas-adizero-evo-sl/{code}.html"
    p = payload(url=url, style_code=code, title="Zapatillas Adizero EVO SL | adidas Argentina")
    p["jsonld"][0].update({"sku": code, "name": "Zapatillas Adizero EVO SL"})
    p["embedded"] = {"code": code, "gender": gender}
    return p


def test_capture_women_unlinks_mapped_code(env: Env) -> None:  # noqa: F811
    env.st.upsert_listing(_listing("dexter", "ADKI4256", "KI4256", EVO), T0)
    env.add(_evo_payload("KI4256", "W"))
    batch = env.process()
    assert batch.counts == {"processed": 1}
    assert _status(env.st, "KI4256") == {(None, "unmapped", "género mujer")}
    assert [u.style_code for u in env.st.unlinked_codes()] == ["KI4256"]
    row = env.st._one("SELECT report FROM runs ORDER BY id DESC LIMIT 1")
    assert row is not None and "KI4256 desvinculado de adidas Adizero Evo SL" in str(row["report"])
    # no entra en el historial del modelo (las alertas salen de ahí)
    assert env.st.history(EVO) == []
    # una captura posterior de la misma página diciendo hombre lo vuelve a vincular
    env.add(_evo_payload("KI4256", "M"), ts=T0 + timedelta(hours=1))
    env.process(now=T0 + timedelta(hours=1))
    assert _status(env.st, "KI4256") == {(EVO, "mapped", None)}
    assert env.st.unlinked_codes() == []


@pytest.mark.parametrize("gender", ["M", "U", None])
def test_capture_men_or_unknown_keeps_mapping(env: Env, gender: str | None) -> None:  # noqa: F811
    p = _evo_payload("KI4257", gender or "M")
    if gender is None:
        del p["embedded"]["gender"]
    env.add(p)
    env.process()
    assert _status(env.st, "KI4257") == {(EVO, "mapped", None)}
    assert env.st.unlinked_codes() == []


def test_capture_women_unmapped_code_is_not_unlinked(env: Env) -> None:  # noqa: F811
    env.add(_evo_payload("ZZ1234", "W"))
    env.process()
    assert env.st.unlinked_codes() == []


def test_capture_excluded_variant_suggests_new_model(env: Env) -> None:  # noqa: F811
    p = _evo_payload("ZZ1234", "M")
    p["jsonld"][0]["name"] = "Zapatillas Adizero EVO SL Exo"
    env.add(p)
    env.process()
    (x,) = [x for x in env.st.listings() if x.listing.style_code == "ZZ1234"]
    assert x.listing.status is ListingStatus.UNMAPPED
    assert x.listing.suggested_new_model == "adidas Adizero Evo SL EXO"
    assert x.listing.suggested_model is None
    assert URL  # el payload base sigue siendo el del Adios Pro 4


# ---------------- heartbeat ----------------


def test_heartbeat_variants_and_unlinked(storage: Any, stores: StoresConfig) -> None:
    now = T0
    exo = "adidas Adizero Evo SL EXO"
    run = storage.start_run("newsport", now)
    for pid, code, price in (("P1", "KI4763", 250_000_00), ("P2", "KI4764", 270_000_00)):
        lid = storage.upsert_listing(
            _listing("newsport", pid, code, None, suggested_new_model=exo), now
        )
        storage.insert_snapshots(lid, run, [_snap("43", list_price=price, sale=price)], now)
    old = now - timedelta(days=3)  # variante vieja: ya avisada
    storage.upsert_listing(
        _listing("dexter", "Q", "KI1111", None, suggested_new_model="adidas Adizero Evo SL ZIP"),
        old,
    )
    storage.upsert_listing(_listing("dexter", "R", "JR9999", None), now)
    storage.upsert_listing(_listing("dexter", "S", "KI4256", EVO), now)
    storage.unlink_code("KI4256", EVO, "género mujer", now)
    hb = heartbeat.build(storage, stores, load_schedule(), now, automatic=[])
    text = hb.text
    assert "Códigos nuevos sin mapear: JR9999 (map-code)" in text  # sin variantes ni desvinculados
    assert "⚠️ KI4256 desvinculado de adidas Adizero Evo SL (género mujer)" in text
    assert "Variantes nuevas detectadas" in text
    assert f"• {exo}: 2 colores (KI4763, KI4764) · lista $250.000–$270.000 · newsport" in text
    assert "ZIP" not in text
    assert hb.warnings == 1


# ---------------- add-model ----------------


def test_add_model_inserts_after_brand_and_keeps_comments(tracked_copy: Path) -> None:
    before = tracked_copy.read_text()
    codes = add_model(
        tracked_copy,
        "adidas Adizero Evo SL Exo",
        brand="adidas",
        codes=["ki4763", "KI4763", "KI4764"],
        search_terms=["evo sl exo", " "],
        exclude_terms=["mujer"],
        today=datetime(2026, 12, 16).date(),
    )
    assert codes == ["KI4763", "KI4764"]
    text = tracked_copy.read_text()
    assert text.startswith(before.split("models:")[0])  # cabecera y comentarios intactos
    assert all(line in text for line in before.splitlines() if line.strip().startswith("#"))
    tail = text.split('  - name: "adidas Adizero Evo SL ATR"')[1]
    assert tail.endswith(
        """
  - name: "adidas Adizero Evo SL Exo"
    brand: adidas
    search_terms: ["evo sl exo"]
    exclude_terms: ["mujer"]
    style_codes:
      - KI4763   # agregado con add-model el 2026-12-16
      - KI4764   # agregado con add-model el 2026-12-16
"""
    )
    # una Nike va con las Nike, antes del comentario de sección de adidas
    add_model(tracked_copy, "Nike Pegasus Plus", brand="nike", codes=[], search_terms=["pegasus"])
    text = tracked_copy.read_text()
    i, j = text.index("Nike Pegasus Plus"), text.index("# ---------------- adidas")
    assert i < j and '\n\n  - name: "Nike Pegasus Plus"' in text
    assert "\n\n\n" not in text


@pytest.mark.parametrize(
    ("kw", "match"),
    [
        ({"name": EVO}, "ya existe"),
        ({"codes": ["JR4728"]}, "ya está en"),
        ({"codes": ["HQ2050-001"]}, "no es un código adidas"),
        ({"search_terms": []}, "término"),
        ({"brand": "puma"}, "marca"),
    ],
)
def test_add_model_errors(tracked_copy: Path, kw: dict[str, Any], match: str) -> None:
    args: dict[str, Any] = {
        "name": "adidas X",
        "brand": "adidas",
        "codes": ["ZZ1234"],
        "search_terms": ["x"],
    }
    args.update(kw)
    before = tracked_copy.read_text()
    with pytest.raises(ValueError, match=match):
        add_model(tracked_copy, args.pop("name"), **args)
    assert tracked_copy.read_text() == before


def test_infer_brand() -> None:
    assert infer_brand("adidas Adizero Evo SL Woven", []) == "adidas"
    assert infer_brand("Nike Pegasus", []) == "nike"
    assert infer_brand("Pegasus", ["HQ2050-001"]) == "nike"
    with pytest.raises(ValueError, match="--brand"):
        infer_brand("Pegasus", [])


def test_add_model_cli_links_existing_listings(
    tracked_copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from running_deals import cli, config
    from running_deals.storage.sqlite import SqliteStorage

    for name in ("stores.yaml", "schedule.yaml", "size_charts.yaml"):
        shutil.copy(config.CONFIG_DIR / name, tracked_copy.parent / name)
    db = tmp_path / "rd.sqlite"
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)  # nunca el .env real (Supabase)
    monkeypatch.setattr(cli, "CONFIG_DIR", tracked_copy.parent)
    monkeypatch.setattr(config, "CONFIG_DIR", tracked_copy.parent)
    monkeypatch.setenv("RD_STORAGE", "sqlite")
    monkeypatch.setenv("RD_DB", str(db))
    st = SqliteStorage(db)
    st.init_schema()
    st.sync_stores(config.load_stores().stores)
    st.sync_models(config.load_tracked().models)
    st.upsert_listing(
        _listing("newsport", "P1", "KI4763", None, suggested_new_model="adidas Adizero Evo SL EXO"),
        T0,
    )
    st.close()
    res = CliRunner().invoke(
        cli.app,
        [
            "add-model",
            "adidas Adizero Evo SL EXO",
            "--codes",
            "KI4763, KI4764",
            "--search-terms",
            "evo sl exo",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "Listings vinculados: 1" in res.output
    st = SqliteStorage(db)
    (x,) = st.listings()
    assert (x.listing.model_name, x.listing.status) == (
        "adidas Adizero Evo SL EXO",
        ListingStatus.MAPPED,
    )
    assert "adidas Adizero Evo SL EXO" in (tracked_copy.parent / "tracked.yaml").read_text()
    st.close()
    res = CliRunner().invoke(
        cli.app, ["add-model", "adidas Adizero Evo SL EXO", "--codes", "", "--search-terms", "x"]
    )
    assert res.exit_code == 1 and "ya existe" in res.output


def test_all_terrain_title_is_atr(tracked: TrackedConfig) -> None:
    """HQ3301 en Newsport: "Evo Sl All Terrain" es el ATR, no el Evo SL común."""
    from running_deals.collectors.common import covering_model, norm_title

    assert norm_title("Zapatillas Adizero Evo Sl All Terrain  Hombre") == (
        "zapatillas adizero evo sl atr hombre"
    )
    m = covering_model(tracked, "Zapatillas Adidas Running Adizero Evo Sl All Terrain Hombre",
                       brand="adidas")  # fmt: skip
    assert m is not None and m.name == "adidas Adizero Evo SL ATR"


# ---------------- códigos mapeados a revisar (review_codes) ----------------

ATR = "adidas Adizero Evo SL ATR"


def _hq_payload(name: str) -> dict[str, Any]:
    p = _evo_payload("HQ3301", "M")
    p["jsonld"][0]["name"] = name
    return p


def test_review_code_mapped_until_capture_says_otherwise(env: Env) -> None:  # noqa: F811
    from running_deals.ops import review_body

    env.st.upsert_listing(_listing("newsport", "78269", "HQ3301", ATR), T0)
    assert _status(env.st, "HQ3301") == {(ATR, "mapped", None)}
    body = review_body(env.st, T0, env.tracked)
    assert body is not None and "`HQ3301` → adidas Adizero Evo SL ATR: pendiente" in body
    # la página propia dice Evo SL común: se desvincula en todas las tiendas
    env.add(_hq_payload("Zapatillas Adizero EVO SL"))
    env.process()
    assert _status(env.st, "HQ3301") == {(None, "unmapped", "captura dice adidas Adizero Evo SL")}
    (u,) = env.st.unlinked_codes()
    assert (u.style_code, u.model_name) == ("HQ3301", ATR)
    body = review_body(env.st, T0, env.tracked)
    assert body is not None and "⚠️ desvinculado el 16/12: captura dice adidas Adizero Evo SL" in (
        body
    )


def test_review_code_confirmed_by_capture(env: Env) -> None:  # noqa: F811
    from running_deals.ops import review_body

    env.st.upsert_listing(_listing("newsport", "78269", "HQ3301", ATR), T0)
    env.add(_hq_payload("Zapatillas Adizero Evo SL ATR"))
    env.process()
    assert _status(env.st, "HQ3301") == {(ATR, "mapped", None)}
    assert env.st.unlinked_codes() == []
    body = review_body(env.st, T0, env.tracked)
    assert body is not None and "✅ confirmado por la captura del 16/12" in body


def test_review_codes_must_be_tracked() -> None:
    from running_deals.config import TrackedModel

    with pytest.raises(ValueError, match="review_codes fuera de style_codes"):
        TrackedModel(name="x", brand="adidas", search_terms=["x"], style_codes=["KI7833"],
                     review_codes=["HQ3301"])  # fmt: skip


def test_new_atr_codes_are_mapped(tracked: TrackedConfig) -> None:
    by_code = tracked.model_by_code()
    assert by_code["KK0311"].name == ATR and by_code["HQ3301"].name == ATR
    assert by_code["HQ3301"].review_codes == ["HQ3301"]
