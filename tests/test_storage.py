"""Contrato de storage: el mismo set sobre SQLite y Postgres.

Postgres corre solo si existe RD_TEST_PG_URL (CI con service container; local con
`scripts/test_pg.sh up`). Los tests de Postgres usan la base local de Docker: no tocan la red.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from running_deals.config import StoresConfig, TrackedConfig
from running_deals.domain import (
    CollectorReport,
    Listing,
    ListingStatus,
    PriceSnapshot,
    RunStatus,
    SizeInfo,
    SizeSystem,
)
from running_deals.storage.sql import SqlStorage, as_utc
from running_deals.storage.sqlite import SqliteStorage

PG_URL = os.environ.get("RD_TEST_PG_URL")
PG_ADMIN_URL = os.environ.get("RD_TEST_PG_ADMIN_URL")
needs_pg = pytest.mark.skipif(not PG_URL, reason="sin RD_TEST_PG_URL (scripts/test_pg.sh up)")

T0 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
MODEL = "adidas Adizero Adios Pro 4"


def _reset_pg(url: str) -> None:
    """Borra todo lo que creó rd_pipeline (sin tocar sus privilegios sobre el schema)."""
    import psycopg

    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            """DO $$ DECLARE r record; BEGIN
                 FOR r IN SELECT c.relname FROM pg_class c
                          JOIN pg_namespace n ON n.oid = c.relnamespace
                          WHERE n.nspname = 'public' AND c.relkind = 'v'
                            AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)
                 LOOP EXECUTE format('DROP VIEW IF EXISTS public.%I CASCADE', r.relname); END LOOP;
                 FOR r IN SELECT c.relname FROM pg_class c
                          JOIN pg_namespace n ON n.oid = c.relnamespace
                          WHERE n.nspname = 'public' AND c.relkind = 'r'
                            AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)
                 LOOP EXECUTE format('DROP TABLE IF EXISTS public.%I CASCADE', r.relname); END LOOP;
               END $$"""
        )
        conn.execute("DROP FUNCTION IF EXISTS snapshots_append_only() CASCADE")
        conn.execute("DROP FUNCTION IF EXISTS manual_captures_rate_limit() CASCADE")


def _open(kind: str, tracked: TrackedConfig, stores: StoresConfig) -> SqlStorage:
    storage: SqlStorage
    if kind == "sqlite":
        storage = SqliteStorage(":memory:")
    else:
        from running_deals.storage.postgres import PostgresStorage

        assert PG_URL
        _reset_pg(PG_URL)
        storage = PostgresStorage(PG_URL)
        storage.migrate()  # en producción solo lo hace el tick de GitHub (`migrate`)
    storage.init_schema()
    storage.sync_stores(stores.stores)
    storage.sync_models(tracked.models)
    return storage


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=needs_pg)])
def st(request: Any, tracked: TrackedConfig, stores: StoresConfig) -> Iterator[SqlStorage]:
    storage = _open(request.param, tracked, stores)
    yield storage
    storage.close()


@pytest.fixture
def pg(tracked: TrackedConfig, stores: StoresConfig) -> Iterator[SqlStorage]:
    if not PG_URL:
        pytest.skip("sin RD_TEST_PG_URL (scripts/test_pg.sh up)")
    storage = _open("postgres", tracked, stores)
    yield storage
    storage.close()


def _listing(pid: str = "P1", code: str = "KH7343") -> Listing:
    return Listing(
        store="newsport",
        store_product_id=pid,
        url=f"https://example.test/{pid}",
        title="Adios Pro 4",
        style_code=code,
        brand="adidas",
        model_name=MODEL,
        status=ListingStatus.MAPPED,
    )


def _snap(size: str, *, sale: int = 100_00, ts: datetime = T0, **kw: Any) -> PriceSnapshot:
    base = PriceSnapshot(
        store="newsport",
        store_product_id="P1",
        ts=ts,
        size=SizeInfo(size, SizeSystem.AR, Decimal("10.5") if size == "43" else None),
        list_price=200_00,
        sale_price=sale,
        currency="ARS",
        in_stock=True,
        stock_qty=3,
        seller_id="1",
        promo_tags={"a": 1, "b": [1, 2]},
    )
    return replace(base, **kw)


def _run(st: SqlStorage, ts: datetime) -> int:
    return st.start_run("newsport", ts)


def _count(st: SqlStorage, table: str) -> int:
    row = st._one(f"SELECT count(*) AS n FROM {table}")
    assert row is not None
    return int(row["n"])


def _rows(st: SqlStorage) -> list[tuple[str, int, bool]]:
    return [
        (r["size_raw"], r["sale_price"], bool(r["in_stock"]))
        for r in st._all("SELECT size_raw, sale_price, in_stock FROM price_snapshots ORDER BY id")
    ]


# ---------------- snapshots solo con cambios ----------------


def test_first_write_inserts_all_and_observes(st: SqlStorage) -> None:
    lid = st.upsert_listing(_listing(), T0)
    w = st.insert_snapshots(lid, _run(st, T0), [_snap("42"), _snap("43")], T0)
    assert (w.inserted, w.unchanged, w.gone) == (2, 0, 0)
    assert _count(st, "observations") == 1


def test_unchanged_does_not_insert(st: SqlStorage) -> None:
    lid = st.upsert_listing(_listing(), T0)
    st.insert_snapshots(lid, _run(st, T0), [_snap("42"), _snap("43")], T0)
    t1 = T0 + timedelta(hours=3)
    w = st.insert_snapshots(lid, _run(st, t1), [_snap("42", ts=t1), _snap("43", ts=t1)], t1)
    assert (w.inserted, w.unchanged) == (0, 2)
    assert _count(st, "price_snapshots") == 2
    assert _count(st, "observations") == 2


def test_price_change_inserts_only_that_size(st: SqlStorage) -> None:
    lid = st.upsert_listing(_listing(), T0)
    st.insert_snapshots(lid, _run(st, T0), [_snap("42"), _snap("43")], T0)
    w = st.insert_snapshots(lid, _run(st, T0), [_snap("42"), _snap("43", sale=90_00)], T0)
    assert (w.inserted, w.unchanged) == (1, 1)
    assert _rows(st)[-1] == ("43", 90_00, True)


@pytest.mark.parametrize(
    ("change", "inserts"),
    [
        ({"stock_qty": 1}, False),  # stock_qty a solas no cuenta
        ({"promo_tags": {"b": [1, 2], "a": 1}}, False),  # mismo JSON, otro orden
        ({"promo_tags": {"a": 2, "b": [1, 2]}}, True),
        ({"promo_tags": {}}, True),
        ({"in_stock": False}, True),
        ({"list_price": 210_00}, True),
        ({"seller_id": "2"}, True),
    ],
)
def test_change_detection(st: SqlStorage, change: dict[str, Any], inserts: bool) -> None:
    lid = st.upsert_listing(_listing(), T0)
    st.insert_snapshots(lid, _run(st, T0), [_snap("43")], T0)
    w = st.insert_snapshots(lid, _run(st, T0), [_snap("43", **change)], T0)
    assert w.inserted == int(inserts)


def test_size_that_disappears_goes_out_of_stock_once(st: SqlStorage) -> None:
    lid = st.upsert_listing(_listing(), T0)
    st.insert_snapshots(lid, _run(st, T0), [_snap("42"), _snap("43")], T0)
    w = st.insert_snapshots(lid, _run(st, T0), [_snap("42")], T0)
    assert (w.inserted, w.gone) == (1, 1)
    assert _rows(st)[-1] == ("43", 100_00, False)
    # sigue sin aparecer: no se repite
    w = st.insert_snapshots(lid, _run(st, T0), [_snap("42")], T0)
    assert (w.inserted, w.gone) == (0, 0)


def test_listing_gone_marks_all_sizes_out_of_stock(st: SqlStorage) -> None:
    lid = st.upsert_listing(_listing(), T0)
    st.insert_snapshots(lid, _run(st, T0), [_snap("42"), _snap("43", in_stock=False)], T0)
    w = st.insert_snapshots(lid, _run(st, T0), [], T0)
    assert (w.inserted, w.gone) == (1, 1)  # el 43 ya estaba sin stock
    assert _rows(st)[-1] == ("42", 100_00, False)


def test_snapshots_are_append_only(st: SqlStorage) -> None:
    lid = st.upsert_listing(_listing(), T0)
    st.insert_snapshots(lid, _run(st, T0), [_snap("43")], T0)
    with pytest.raises(Exception, match="append-only"), st._tx():
        st._execute("UPDATE price_snapshots SET sale_price = 1")
    with pytest.raises(Exception, match="append-only"), st._tx():
        st._execute("DELETE FROM price_snapshots")


def test_source_and_mark_missing(st: SqlStorage) -> None:
    lid = st.upsert_listing(_listing(), T0)
    st.insert_snapshots(lid, _run(st, T0), [_snap("42"), _snap("43")], T0, source="manual_capture")
    # captura sin talles visibles: no dice nada del stock
    w = st.insert_snapshots(lid, _run(st, T0), [_snap("*")], T0, mark_missing=False)
    assert (w.inserted, w.gone) == (1, 0)
    sources = [r["source"] for r in st._all("SELECT source FROM price_snapshots ORDER BY id")]
    assert sources == ["manual_capture", "manual_capture", "collector"]


# ---------------- capturas manuales ----------------

URL = "https://www.adidas.com.ar/zapatillas-adizero-adios-pro-4/JP6623.html"


def _capture(st: SqlStorage, ts: datetime = T0, url: str = URL) -> int:
    code = url.rsplit("/", 1)[1].removesuffix(".html")
    return st.insert_capture(url, code, {"url": url, "n": 1}, "0.1.0", ts)


def test_capture_claim_finish_clears_payload(st: SqlStorage) -> None:
    cid = _capture(st)
    (c,) = st.claim_captures(T0)
    assert (c.id, c.status, c.payload) == (cid, "processing", {"url": URL, "n": 1})
    assert st.claim_captures(T0) == []  # ya tomada
    st.finish_capture(
        cid, T0, "processed", sale_price=499_999_00, list_price=499_999_00, raw_ref="file:x"
    )
    (row,) = st.captures()
    assert (row.status, row.payload, row.raw_ref, row.sale_price) == (
        "processed",
        None,
        "file:x",
        499_999_00,
    )


def test_capture_error_keeps_payload_and_purges_later(st: SqlStorage) -> None:
    cid = _capture(st)
    st.claim_captures(T0)
    st.finish_capture(cid, T0, "error", error="boom", keep_payload=True)
    assert st.captures()[0].payload is not None
    assert st.purge_capture_payloads(T0) == 0  # todavía no es vieja
    assert st.purge_capture_payloads(T0 + timedelta(days=31)) == 1
    assert st.captures()[0].payload is None


def test_claim_retakes_stale_processing(st: SqlStorage) -> None:
    _capture(st)
    st.claim_captures(T0)
    assert st.claim_captures(T0 + timedelta(minutes=10)) == []
    assert len(st.claim_captures(T0 + timedelta(minutes=31))) == 1


def test_duplicate_capture_window(st: SqlStorage) -> None:
    first = _capture(st, T0)
    st.claim_captures(T0)
    st.finish_capture(first, T0, "processed", sale_price=100, list_price=200)
    _capture(st, T0 + timedelta(minutes=9))
    _capture(st, T0 + timedelta(minutes=11))
    c9, c11 = st.claim_captures(T0 + timedelta(minutes=12))
    assert st.duplicate_capture(c9, 100, 200, timedelta(minutes=10)) == first
    assert st.duplicate_capture(c9, 90, 200, timedelta(minutes=10)) is None  # otro precio
    assert st.duplicate_capture(c11, 100, 200, timedelta(minutes=10)) is None  # fuera de ventana


def test_capture_stats_and_listing(st: SqlStorage) -> None:
    a = _capture(st, T0)
    _capture(st, T0 + timedelta(minutes=1))
    st.claim_captures(T0, limit=1)
    st.finish_capture(a, T0, "rejected", error="prueba")
    stats = st.capture_stats(T0 - timedelta(hours=1))
    assert stats.by_status == {"rejected": 1, "pending": 1}
    assert stats.oldest_pending == T0 + timedelta(minutes=1)
    assert [c.status for c in st.captures(status="rejected")] == ["rejected"]
    assert [c.id for c in st.captures(limit=1)] == [a + 1]  # más nueva primero


def test_reference_prices_and_last_capture(st: SqlStorage) -> None:
    manual = replace(
        _listing("JP6623", "JP6623"),
        store="adidas_manual",
        url=URL,
    )
    lid = st.upsert_listing(manual, T0)
    run = st.start_run("adidas_manual", T0)
    snap = replace(_snap("43"), store="adidas_manual", store_product_id="JP6623")
    st.insert_snapshots(lid, run, [snap], T0, source="manual_capture")
    # mismo precio 5 días después: no hay snapshot nuevo, pero la referencia se "renueva"
    t5 = T0 + timedelta(days=5)
    st.insert_snapshots(
        lid, st.start_run("adidas_manual", t5), [replace(snap, ts=t5)], t5, source="manual_capture"
    )
    (ref,) = st._all("SELECT * FROM reference_prices WHERE style_code = 'JP6623'")
    assert (ref["source"], ref["reference_price"]) == ("manual_capture", 200_00)
    assert as_utc(ref["ts"]) == t5
    assert st.last_capture_by_model() == {MODEL: t5}

    # Desde la página de otro color: `*` con una lista más alta. Después, la página propia
    # baja la lista: manda la última (el `*` viejo no infla la referencia).
    t6, t7 = T0 + timedelta(days=6), T0 + timedelta(days=7)
    star = replace(snap, size=SizeInfo("*", SizeSystem.AR, None), list_price=300_00, ts=t6)
    st.insert_snapshots(
        lid,
        st.start_run("adidas_manual", t6),
        [star],
        t6,
        source="manual_capture",
        mark_missing=False,
    )
    (ref,) = st._all("SELECT * FROM reference_prices WHERE style_code = 'JP6623'")
    assert ref["reference_price"] == 300_00
    lower = replace(snap, list_price=250_00, sale_price=250_00, ts=t7)
    st.insert_snapshots(
        lid,
        st.start_run("adidas_manual", t7),
        [lower],
        t7,
        source="manual_capture",
        mark_missing=False,
    )
    (ref,) = st._all("SELECT * FROM reference_prices WHERE style_code = 'JP6623'")
    assert ref["reference_price"] == 250_00


# ---------------- listings, corridas, kv, consultas ----------------


def test_upsert_listing_is_idempotent_and_maps(st: SqlStorage) -> None:
    unmapped = replace(_listing("P2", "JR4729"), model_name=None, status=ListingStatus.UNMAPPED)
    a = st.upsert_listing(unmapped, T0)
    assert st.upsert_listing(unmapped, T0 + timedelta(hours=1)) == a
    assert [x.listing.status for x in st.unmapped_since(T0)] == [ListingStatus.UNMAPPED]
    assert st.map_code("JR4729", MODEL) == 1
    (x,) = st.listings("newsport")
    assert x.listing.status is ListingStatus.MAPPED and x.listing.model_name == MODEL


def test_runs_queries(st: SqlStorage) -> None:
    r1 = st.start_run("newsport", T0)
    st.finish_run(
        r1,
        T0,
        RunStatus.OK,
        n_listings=1,
        n_snapshots=2,
        n_requests=3,
        error=None,
        report=CollectorReport(size_issues=["x"]),
    )
    r2 = st.start_run("newsport", T0 + timedelta(hours=3))
    st.finish_run(
        r2,
        T0 + timedelta(hours=3),
        RunStatus.BLOCKED,
        n_listings=0,
        n_snapshots=0,
        n_requests=1,
        error="akamai",
        report=CollectorReport(),
    )
    assert st.last_run_started("newsport") == T0 + timedelta(hours=3)
    assert st.last_ok_run("newsport") == T0
    assert [r.status for r in st.runs_since(T0 + timedelta(hours=1))] == ["blocked"]
    assert [r.id for r in st.last_runs(5)] == [r2, r1]
    assert st.last_run_started("dexter") is None


def test_history_and_counts(st: SqlStorage) -> None:
    lid = st.upsert_listing(_listing(), T0)
    st.insert_snapshots(lid, _run(st, T0), [_snap("42"), _snap("43")], T0)
    rows = st.history(MODEL, size_us="10.5")
    assert [(r.size_raw, r.sale_price, r.ts) for r in rows] == [("43", 100_00, T0)]
    assert st.snapshots_since(T0) == 2
    assert st.snapshots_since(T0 + timedelta(seconds=1)) == 0
    assert st.db_size_bytes() > 0


def test_kv(st: SqlStorage) -> None:
    assert st.kv_get("heartbeat_last_sent") is None
    st.kv_set("heartbeat_last_sent", "2026-12-15", T0)
    st.kv_set("heartbeat_last_sent", "2026-12-16", T0)
    assert st.kv_get("heartbeat_last_sent") == "2026-12-16"


# ---------------- solo Postgres ----------------


def test_pg_0004_repairs_partial_0002(pg: SqlStorage) -> None:
    """Supabase quedó con una 0002 intermedia (sin color_name ni la lista por listing en
    reference_prices): la 0004 lo completa."""
    from running_deals.storage.postgres import PostgresStorage

    st = pg
    assert isinstance(st, PostgresStorage)
    with st._tx():
        st._execute("DROP VIEW reference_prices")
        st._execute("ALTER TABLE listings DROP COLUMN color_name")
        st._execute("DELETE FROM schema_migrations WHERE version = '0004'")
    assert st.migrate() == ["0004_fix_0002_drift.sql"]
    cols = {
        r["column_name"]
        for r in st._all(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'listings'"
        )
    }
    assert "color_name" in cols
    view = st._one("SELECT pg_get_viewdef('reference_prices'::regclass) AS d")
    assert view is not None and "lst" in view["d"]
    assert st.migrate() == []


def test_pg_migrate_is_idempotent_and_locks_down(pg: SqlStorage) -> None:
    st = pg
    from running_deals.storage.postgres import PostgresStorage, migration_files

    assert isinstance(st, PostgresStorage)
    assert st.migrate() == []  # ya aplicadas por el fixture
    versions = [r["version"] for r in st._all("SELECT version FROM schema_migrations")]
    assert versions == [v for v, _ in migration_files()]
    tables = [
        r["relname"]
        for r in st._all(
            """SELECT c.relname, c.relrowsecurity FROM pg_class c
               JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE n.nspname = 'public' AND c.relkind = 'r' AND NOT c.relrowsecurity"""
        )
    ]
    assert tables == []  # RLS en todas
    exposed = st._all(
        """SELECT table_name, grantee FROM information_schema.role_table_grants
           WHERE table_schema = 'public' AND grantee IN ('anon', 'authenticated')"""
    )
    assert exposed == []  # nada a nivel tabla
    cols = st._all(
        """SELECT table_name, column_name, grantee, privilege_type
           FROM information_schema.column_privileges
           WHERE table_schema = 'public' AND grantee IN ('anon', 'authenticated')
           ORDER BY column_name"""
    )
    # solo INSERT de anon en 4 columnas de manual_captures
    assert [
        (r["table_name"], r["column_name"], r["grantee"], r["privilege_type"]) for r in cols
    ] == [
        ("manual_captures", c, "anon", "INSERT")
        for c in ["payload", "script_version", "style_code", "url"]
    ]


def test_pg_schema_matches_sqlite(pg: SqlStorage) -> None:
    st = pg
    lite = SqliteStorage(":memory:")
    lite.init_schema()
    lite_cols = {
        (t, c["name"])
        for t in [r["name"] for r in lite._all("SELECT name FROM sqlite_master WHERE type='table'")]
        for c in lite._all(f"PRAGMA table_info({t})")
    }
    pg_cols = {
        (r["table_name"], r["column_name"])
        for r in st._all(
            """SELECT table_name, column_name FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name != 'schema_migrations'
                 AND table_name IN (SELECT tablename FROM pg_tables WHERE schemaname='public')"""
        )
    }
    assert lite_cols == pg_cols


def test_pg_init_schema_never_migrates(pg: SqlStorage) -> None:
    """Fuera del tick de GitHub nadie migra: con una migración pendiente o desconocida, frena."""
    from running_deals.storage.postgres import PendingMigrationsError, PostgresStorage

    st = pg
    assert isinstance(st, PostgresStorage)
    st.init_schema()  # al día: no hace nada
    st._execute("DELETE FROM schema_migrations WHERE version = '0004'")
    with pytest.raises(PendingMigrationsError, match="pendientes \\(0004_fix_0002_drift.sql\\)"):
        st.init_schema()
    applied = st._one("SELECT count(*) AS n FROM schema_migrations WHERE version = '0004'")
    assert applied is not None and applied["n"] == 0  # no la aplicó
    st._execute("INSERT INTO schema_migrations(version, name) VALUES ('0004', 'x'), ('9999', 'y')")
    with pytest.raises(PendingMigrationsError, match="no conoce \\(9999\\)"):
        st.init_schema()


def test_migrate_command_refuses_outside_github_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from running_deals import cli

    class FakePg:
        migrated = False

        def migrate(self) -> list[str]:
            self.migrated = True
            return []

    fake = FakePg()
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(cli, "_storage", lambda: fake)
    monkeypatch.setattr("running_deals.storage.postgres.PostgresStorage", FakePg)
    res = CliRunner().invoke(cli.app, ["migrate"])
    assert res.exit_code == 1 and "solo corre en el tick de GitHub" in res.output
    assert not fake.migrated


@pytest.mark.skipif(not PG_ADMIN_URL, reason="sin RD_TEST_PG_ADMIN_URL")
def test_pg_refuses_superuser() -> None:
    from running_deals.storage.postgres import PostgresStorage

    assert PG_ADMIN_URL
    admin = PostgresStorage(PG_ADMIN_URL)
    try:
        with pytest.raises(RuntimeError, match="rd_pipeline"):
            admin.migrate()
    finally:
        admin.close()


# ---------------- selección del motor y .env ----------------


def test_storage_kind_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    from running_deals.storage.factory import describe, storage_kind

    monkeypatch.delenv("RD_STORAGE", raising=False)
    monkeypatch.delenv("SUPABASE_DB_URL", raising=False)
    assert storage_kind() == "sqlite"
    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://rd_pipeline.ref:secreto@pooler.host:5432/x")
    assert storage_kind() == "postgres"
    assert describe() == "Postgres en pooler.host:5432"  # sin usuario ni contraseña
    monkeypatch.setenv("RD_STORAGE", "sqlite")
    assert storage_kind() == "sqlite"
    monkeypatch.setenv("RD_STORAGE", "mysql")
    with pytest.raises(ValueError):
        storage_kind()


def test_dotenv_parsing_and_env_priority(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from running_deals.env import load_dotenv, parse_dotenv

    text = "# comentario\nA=1\nexport B=\"dos tres\"\nC='x=y'\nVACIA=\n\nsin_igual\n"
    assert parse_dotenv(text) == {"A": "1", "B": "dos tres", "C": "x=y", "VACIA": ""}
    env = tmp_path / ".env"
    env.write_text("RD_T_A=archivo\nRD_T_B=archivo\n")
    monkeypatch.setenv("RD_T_A", "entorno")
    monkeypatch.delenv("RD_T_B", raising=False)
    load_dotenv(env)
    assert os.environ["RD_T_A"] == "entorno"  # GitHub Secrets / entorno mandan
    assert os.environ["RD_T_B"] == "archivo"


# ---------------- Data API: qué puede hacer anon (solo Postgres) ----------------


def _anon(st: SqlStorage) -> Any:
    """Conexión admin con SET ROLE anon: lo mismo que hace PostgREST con la publishable key."""
    import psycopg

    assert PG_ADMIN_URL
    conn = psycopg.connect(PG_ADMIN_URL, autocommit=True)
    conn.execute("SET ROLE anon")
    return conn


ANON_INSERT = (
    "INSERT INTO manual_captures(url, style_code, payload, script_version) VALUES (%s,%s,%s,%s)"
)


@pytest.mark.skipif(not PG_ADMIN_URL, reason="sin RD_TEST_PG_ADMIN_URL")
def test_pg_anon_can_only_insert(pg: SqlStorage) -> None:
    import psycopg
    from psycopg.types.json import Jsonb

    with _anon(pg) as conn:
        conn.execute(ANON_INSERT, (URL, "JP6623", Jsonb({"a": 1}), "0.1.0"))
        assert _count(pg, "manual_captures") == 1
        denied = [
            "SELECT * FROM manual_captures",
            "UPDATE manual_captures SET status = 'processed'",
            "DELETE FROM manual_captures",
            "SELECT * FROM price_snapshots",
            "INSERT INTO kv(key, value, updated_at) VALUES ('x', 'y', now())",
            "SELECT * FROM reference_prices",
            "SELECT public.manual_captures_rate_limit()",
        ]
        for q in denied:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(q)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # no puede fijar el estado
            conn.execute(
                "INSERT INTO manual_captures(url, style_code, payload, script_version, status) "
                "VALUES (%s,%s,%s,%s,'processed')",
                (URL, "JP6623", Jsonb({}), "0.1.0"),
            )


@pytest.mark.skipif(not PG_ADMIN_URL, reason="sin RD_TEST_PG_ADMIN_URL")
@pytest.mark.parametrize(
    ("url", "code", "payload", "version"),
    [
        ("https://evil.example/x/JP6623.html", "JP6623", {}, "0.1.0"),  # otro sitio
        ("https://www.adidas.com.ar/x/JP6623.html?a=1", "JP6623", {}, "0.1.0"),  # con query
        (URL, "KH7343", {}, "0.1.0"),  # código distinto al de la URL
        (URL, "JP6623", {"x": "a" * 200_001}, "0.1.0"),  # payload gigante
        (URL, "JP6623", [1, 2], "0.1.0"),  # no es un objeto
        (URL, "JP6623", {}, "x" * 21),  # versión larga
    ],
)
def test_pg_anon_constraints(
    pg: SqlStorage, url: str, code: str, payload: Any, version: str
) -> None:
    import psycopg
    from psycopg.types.json import Jsonb

    with _anon(pg) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(ANON_INSERT, (url, code, Jsonb(payload), version))


@pytest.mark.skipif(not PG_ADMIN_URL, reason="sin RD_TEST_PG_ADMIN_URL")
def test_pg_rate_limit_and_lockdown_keeps_grants(pg: SqlStorage) -> None:
    import psycopg
    from psycopg.types.json import Jsonb

    from running_deals.storage.postgres import PostgresStorage

    assert isinstance(pg, PostgresStorage)
    pg.lockdown()  # se repite en cada migrate: no tiene que pisar los permisos de anon
    now = datetime.now(UTC)
    for i in range(59):
        pg.insert_capture(URL, "JP6623", {"i": i}, "0.1.0", now)
    with _anon(pg) as conn:
        conn.execute(ANON_INSERT, (URL, "JP6623", Jsonb({}), "0.1.0"))  # la 60
        with pytest.raises(psycopg.errors.CheckViolation, match="60 capturas"):
            conn.execute(ANON_INSERT, (URL, "JP6623", Jsonb({}), "0.1.0"))


def test_pg_claim_skips_locked_rows(pg: SqlStorage) -> None:
    from running_deals.storage.postgres import PostgresStorage

    assert PG_URL
    _capture(pg)
    other = PostgresStorage(PG_URL)
    try:
        with pg._tx():  # el tick tiene la fila tomada y todavía no hizo commit
            assert len(pg.claim_captures(T0)) == 1
            assert other.claim_captures(T0) == []  # el proceso local la saltea
    finally:
        other.close()


# ---------------- reglas de ofertas y alertas (Fase 5) ----------------


def test_rule_points_only_mapped_with_store_kind(st: SqlStorage) -> None:
    lid = st.upsert_listing(_listing(), T0)
    st.insert_snapshots(lid, _run(st, T0), [_snap("43"), _snap("42")], T0)
    st.upsert_listing(
        replace(_listing("P2", "ZZ0000"), status=ListingStatus.UNMAPPED, model_name=None), T0
    )
    pts = st.rule_points()
    assert {(p.size_raw, p.size_us) for p in pts} == {("43", "10.5"), ("42", None)}
    p = next(p for p in pts if p.size_raw == "43")
    assert (p.store, p.store_kind, p.model_name, p.brand) == (
        "newsport",
        "reseller",
        MODEL,
        "adidas",
    )
    assert (p.sale_price, p.list_price, p.in_stock, p.style_code) == (
        100_00,
        200_00,
        True,
        "KH7343",
    )
    assert p.ts == T0 and p.last_seen == T0


def test_alerts_roundtrip_close_and_sent(st: SqlStorage) -> None:
    from running_deals.storage.base import AlertRow

    a = AlertRow(
        created_at=T0,
        akey=f"{MODEL}|10.5|KH7343",
        model_name=MODEL,
        size_us="10.5",
        style_code="KH7343",
        color_name="Lucid Red",
        rules=["cold_start", "color"],
        flags=["inflated"],
        sale_price=300_00,
        list_price=500_00,
        reference_price=None,
        reference_source=None,
        price_since=T0 - timedelta(days=1),
        stores=[{"store": "dexter", "url": "https://x.test/a"}],
        details={"min_90": 300_00},
    )
    aid = st.insert_alert(a)
    got = st.alerts(open_only=True)
    assert len(got) == 1 and got[0].id == aid
    assert got[0].rules == ["cold_start", "color"] and got[0].flags == ["inflated"]
    assert got[0].stores == a.stores and got[0].details == {"min_90": 300_00}
    assert got[0].sent_at is None and got[0].price_since == a.price_since
    st.mark_alerts_sent([aid], T0)
    st.close_alerts([aid], T0 + timedelta(hours=1))
    assert st.alerts(open_only=True) == []
    (row,) = st.alerts(since=T0)
    assert row.sent_at == T0 and row.closed_at == T0 + timedelta(hours=1)
    assert st.alerts(since=T0 + timedelta(seconds=1)) == []
