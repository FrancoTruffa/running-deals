"""Storage sobre SQLite (stdlib). Schema versionado con PRAGMA user_version."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

from running_deals.config import StoreConfig, TrackedModel
from running_deals.domain import (
    CollectorReport,
    Listing,
    ListingStatus,
    PriceSnapshot,
    RunStatus,
    fmt_size,
)
from running_deals.storage.base import HistoryRow, RunRow, StoredListing

SCHEMA_VERSION = 1


def _iso(ts: datetime) -> str:
    if ts.tzinfo is None:
        raise ValueError("timestamp sin zona horaria: todo se guarda en UTC")
    return ts.astimezone(UTC).isoformat(timespec="seconds")


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class SqliteStorage:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")

    def close(self) -> None:
        self.conn.close()

    # ---------- schema / catálogos ----------

    def init_schema(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"la base tiene schema v{version}, este código conoce v{SCHEMA_VERSION}"
            )
        sql = files("running_deals.storage").joinpath("schema.sql").read_text(encoding="utf-8")
        with self.conn:
            self.conn.executescript(sql)
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def sync_models(self, models: list[TrackedModel]) -> None:
        with self.conn:
            for m in models:
                self.conn.execute(
                    """INSERT INTO models(name, brand, style_codes, successor_of) VALUES (?,?,?,?)
                       ON CONFLICT(name) DO UPDATE SET brand=excluded.brand,
                         style_codes=excluded.style_codes, successor_of=excluded.successor_of""",
                    (m.name, m.brand, json.dumps(m.style_codes), m.successor_of),
                )
            # vincular listings existentes cuyo código ahora está en algún modelo
            for m in models:
                for code in m.style_codes:
                    self._link_code(code, m.name)

    def sync_stores(self, stores: dict[str, StoreConfig]) -> None:
        with self.conn:
            for key, s in stores.items():
                self.conn.execute(
                    """INSERT INTO stores(key, name, platform, base_url, kind) VALUES (?,?,?,?,?)
                       ON CONFLICT(key) DO UPDATE SET name=excluded.name,
                         platform=excluded.platform,
                         base_url=excluded.base_url, kind=excluded.kind""",
                    (key, s.name, s.platform, s.base_url, s.kind.value),
                )

    def _store_id(self, key: str) -> int:
        row = self.conn.execute("SELECT id FROM stores WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise KeyError(f"tienda desconocida: {key} (¿corriste init-db?)")
        return int(row["id"])

    def _model_id(self, name: str | None) -> int | None:
        if name is None:
            return None
        row = self.conn.execute("SELECT id FROM models WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise KeyError(f"modelo desconocido en la base: {name} (¿corriste init-db?)")
        return int(row["id"])

    # ---------- corridas ----------

    def start_run(self, store: str, ts: datetime) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO runs(store_id, started_at) VALUES (?, ?)",
                (self._store_id(store), _iso(ts)),
            )
        return int(cur.lastrowid or 0)

    def finish_run(
        self,
        run_id: int,
        ts: datetime,
        status: RunStatus,
        *,
        n_listings: int,
        n_snapshots: int,
        n_requests: int,
        error: str | None,
        report: CollectorReport,
    ) -> None:
        payload = {
            "unmapped": [asdict(x) for x in report.unmapped],
            "seller_conflicts": report.seller_conflicts,
            "skipped": report.skipped,
            "notes": report.notes,
            "size_issues": report.size_issues,
        }
        with self.conn:
            self.conn.execute(
                """UPDATE runs SET finished_at=?, status=?, n_listings=?, n_snapshots=?,
                   n_requests=?, error=?, report=? WHERE id=?""",
                (
                    _iso(ts),
                    status.value,
                    n_listings,
                    n_snapshots,
                    n_requests,
                    error,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    run_id,
                ),
            )

    def last_run_started(self, store: str) -> datetime | None:
        """Inicio de la última corrida que llegó a hablar con la tienda (incluye blocked).
        No cuenta errores locales sin requests (p. ej. config o Chrome que no abrió)."""
        row = self.conn.execute(
            """SELECT max(r.started_at) FROM runs r JOIN stores s ON s.id = r.store_id
               WHERE s.key = ? AND (r.n_requests > 0 OR r.status = 'blocked'
                                    OR r.status IS NULL)""",
            (store,),
        ).fetchone()
        return _dt(row[0]) if row else None

    def last_runs(self, limit: int = 20) -> list[RunRow]:
        rows = self.conn.execute(
            """SELECT r.*, s.key AS store FROM runs r JOIN stores s ON s.id = r.store_id
               ORDER BY r.id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        return [
            RunRow(
                id=r["id"],
                store=r["store"],
                started_at=_dt(r["started_at"]) or datetime.now(UTC),
                finished_at=_dt(r["finished_at"]),
                status=r["status"],
                n_listings=r["n_listings"],
                n_snapshots=r["n_snapshots"],
                n_requests=r["n_requests"],
                error=r["error"],
            )
            for r in rows
        ]

    # ---------- listings y snapshots ----------

    def upsert_listing(self, listing: Listing, ts: datetime) -> int:
        store_id = self._store_id(listing.store)
        model_id = self._model_id(listing.model_name)
        with self.conn:
            self.conn.execute(
                """INSERT INTO listings(store_id, model_id, url, store_product_id, style_code,
                       title,
                       brand, status, suggested_model, first_seen, last_seen)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(store_id, store_product_id) DO UPDATE SET
                       url=excluded.url, title=excluded.title, brand=excluded.brand,
                       style_code=COALESCE(excluded.style_code, listings.style_code),
                       model_id=COALESCE(excluded.model_id, listings.model_id),
                       status=CASE WHEN COALESCE(excluded.model_id, listings.model_id) IS NULL
                                   THEN 'unmapped' ELSE 'mapped' END,
                       suggested_model=COALESCE(excluded.suggested_model, listings.suggested_model),
                       last_seen=excluded.last_seen""",
                (
                    store_id,
                    model_id,
                    listing.url,
                    listing.store_product_id,
                    listing.style_code,
                    listing.title,
                    listing.brand,
                    listing.status.value,
                    listing.suggested_model,
                    _iso(ts),
                    _iso(ts),
                ),
            )
        row = self.conn.execute(
            "SELECT id FROM listings WHERE store_id=? AND store_product_id=?",
            (store_id, listing.store_product_id),
        ).fetchone()
        return int(row["id"])

    def insert_snapshots(self, listing_id: int, run_id: int, snaps: list[PriceSnapshot]) -> int:
        with self.conn:
            self.conn.executemany(
                """INSERT INTO price_snapshots(ts, run_id, listing_id, size_raw, size_system,
                       size_us,
                       list_price, sale_price, currency, in_stock, stock_qty, seller_id, promo_tags,
                       raw_ref)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    (
                        _iso(s.ts),
                        run_id,
                        listing_id,
                        s.size.size_raw,
                        s.size.size_system.value,
                        fmt_size(s.size.size_us),
                        s.list_price,
                        s.sale_price,
                        s.currency,
                        int(s.in_stock),
                        s.stock_qty,
                        s.seller_id,
                        json.dumps(s.promo_tags, ensure_ascii=False, sort_keys=True),
                        s.raw_ref,
                    )
                    for s in snaps
                ],
            )
        return len(snaps)

    def listings(self, store: str | None = None) -> list[StoredListing]:
        sql = """SELECT l.*, s.key AS store, m.name AS model_name FROM listings l
                 JOIN stores s ON s.id = l.store_id LEFT JOIN models m ON m.id = l.model_id"""
        params: tuple[str, ...] = ()
        if store:
            sql += " WHERE s.key = ?"
            params = (store,)
        return [
            StoredListing(
                id=r["id"],
                listing=Listing(
                    store=r["store"],
                    store_product_id=r["store_product_id"],
                    url=r["url"],
                    title=r["title"],
                    style_code=r["style_code"],
                    brand=r["brand"],
                    model_name=r["model_name"],
                    status=ListingStatus(r["status"]),
                    suggested_model=r["suggested_model"],
                ),
            )
            for r in self.conn.execute(sql + " ORDER BY l.id", params).fetchall()
        ]

    # ---------- mapeo manual ----------

    def _link_code(self, code: str, model_name: str) -> int:
        model_id = self._model_id(model_name)
        cur = self.conn.execute(
            """UPDATE listings SET model_id=?, status='mapped'
               WHERE style_code=? AND (model_id IS NULL OR model_id != ?)""",
            (model_id, code, model_id),
        )
        return cur.rowcount

    def map_code(self, code: str, model_name: str) -> int:
        """Vincula todos los listings con ese código al modelo. Devuelve cuántos cambió."""
        with self.conn:
            return self._link_code(code, model_name)

    # ---------- consultas ----------

    def history(
        self,
        model_name: str,
        *,
        size_us: str | None = None,
        store: str | None = None,
        limit: int = 200,
    ) -> list[HistoryRow]:
        sql = """SELECT p.ts, s.key AS store, l.style_code, l.title, p.size_raw, p.size_system,
                        p.size_us, p.list_price, p.sale_price, p.in_stock, p.stock_qty
                 FROM price_snapshots p
                 JOIN listings l ON l.id = p.listing_id
                 JOIN stores s ON s.id = l.store_id
                 JOIN models m ON m.id = l.model_id
                 WHERE lower(m.name) = lower(?)"""
        params: list[str | int] = [model_name]
        if size_us is not None:
            sql += " AND p.size_us = ?"
            params.append(size_us)
        if store is not None:
            sql += " AND s.key = ?"
            params.append(store)
        sql += " ORDER BY p.ts DESC, s.key, l.style_code, p.size_us LIMIT ?"
        params.append(limit)
        return [
            HistoryRow(
                ts=_dt(r["ts"]) or datetime.now(UTC),
                store=r["store"],
                style_code=r["style_code"],
                title=r["title"],
                size_raw=r["size_raw"],
                size_system=r["size_system"],
                size_us=r["size_us"],
                list_price=r["list_price"],
                sale_price=r["sale_price"],
                in_stock=bool(r["in_stock"]),
                stock_qty=r["stock_qty"],
            )
            for r in self.conn.execute(sql, params).fetchall()
        ]
