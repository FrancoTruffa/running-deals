"""Color de cada listing (cada color tiene su propio código de artículo y su propio listing)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from running_deals.collectors.vtex import product_color
from running_deals.domain import Listing, ListingStatus
from running_deals.sizing import SizeNormalizer
from running_deals.storage.sqlite import SCHEMA_VERSION, SqliteStorage
from tests.conftest import fixture_json
from tests.test_sfcc import _pdp

T0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def test_vtex_color_fields() -> None:
    newsport = fixture_json("newsport", "catalog_search_ft_adios_pro.json.gz")
    assert product_color(newsport[0]) == "VERDE"  # campo "Color"
    nike = fixture_json("nike", "catalog_search_ft_alphafly.json.gz")
    # "Color PDP" (nombre completo) antes que el genérico del item
    assert product_color(nike[0]) == "Apenas verde/tintado voltio/hielo volt/abeto negro"
    assert product_color({"items": [{"color": ["Verde"]}]}) == "Verde"
    assert product_color({"Color": [" "], "items": []}) is None


@pytest.mark.parametrize(
    ("store", "name", "color"),
    [
        ("dexter", "product_adki4780.html.gz", "Naranja"),
        ("moov", "product_nihf1553-301.html.gz", "Marron"),
        ("stockcenter", "product_adkh7343.html.gz", "Blanco"),
        ("stockcenter", "product_nifb1309-103.html.gz", "Gris+Blanco"),
    ],
)
def test_sfcc_color_from_ficha(store: str, name: str, color: str, sizes: SizeNormalizer) -> None:
    assert _pdp(store, name, sizes).color_name == color


def _listing(color: str | None) -> Listing:
    return Listing(
        "newsport",
        "P1",
        "u",
        "Adios Pro 4",
        "JP6623",
        "adidas",
        None,
        ListingStatus.UNMAPPED,
        color_name=color,
    )


def test_storage_keeps_color(storage: SqliteStorage) -> None:
    lid = storage.upsert_listing(_listing("Verde"), T0)
    assert storage.upsert_listing(_listing(None), T0) == lid  # sin dato: no lo borra
    (x,) = storage.listings("newsport")
    assert x.listing.color_name == "Verde"
    storage.upsert_listing(replace(_listing("Blanco")), T0)
    assert storage.listings("newsport")[0].listing.color_name == "Blanco"


def test_old_sqlite_gets_color_column(tmp_path: Path) -> None:
    """Una base local sin color_name (v2, o v3 de antes de este cambio) se actualiza sola."""
    import sqlite3

    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(
        """CREATE TABLE listings (id INTEGER PRIMARY KEY, store_id INTEGER NOT NULL,
             model_id INTEGER, url TEXT NOT NULL, store_product_id TEXT NOT NULL, style_code TEXT,
             title TEXT NOT NULL, brand TEXT, status TEXT NOT NULL, suggested_model TEXT,
             first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
             UNIQUE (store_id, store_product_id));
           PRAGMA user_version = 3;"""
    )
    conn.close()
    st = SqliteStorage(path)
    st.init_schema()
    cols = {r[1] for r in st.conn.execute("PRAGMA table_info(listings)")}
    assert {"color_name", "suggested_new_model", "unmapped_reason"} <= cols
    assert st.conn.execute("SELECT count(*) FROM unlinked_codes").fetchone()[0] == 0
    assert st.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    st.close()
