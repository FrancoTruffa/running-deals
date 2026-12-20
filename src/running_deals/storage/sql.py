"""Implementación SQL compartida entre SQLite y Postgres.

El SQL se escribe una sola vez con placeholders `?`. Cada motor define cómo se ejecuta, cómo
viajan fechas, booleanos y JSON, y cómo se abre una transacción.

Snapshots **solo con cambios**: `insert_snapshots` compara cada talle contra el último snapshot
de ese `(listing, size_raw)` y solo inserta si cambió algo que importa (precios, stock sí/no,
seller, talle US o promo_tags). Cada vez que se mira un listing queda una fila en `observations`,
así se puede saber que un precio siguió vigente sin repetir el snapshot.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from running_deals.config import StoreConfig, TrackedModel
from running_deals.domain import (
    NO_SIZE_RAW,
    CollectorReport,
    Listing,
    ListingStatus,
    PriceSnapshot,
    RunStatus,
    fmt_size,
)
from running_deals.storage.base import (
    AlertRow,
    CaptureRow,
    CaptureStats,
    CaptureStatus,
    HistoryRow,
    ReferenceRow,
    RulePoint,
    RunRow,
    SnapshotWrite,
    StoredListing,
    UnlinkedCode,
    VariantRow,
)

Row = Mapping[str, Any]


def norm_json(value: Any) -> str:
    """JSON canónico (claves ordenadas) para comparar promo_tags entre motores."""
    if isinstance(value, str):
        value = json.loads(value) if value else {}
    return json.dumps(value or {}, ensure_ascii=False, sort_keys=True, default=str)


def as_utc(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    if dt.tzinfo is None:
        raise ValueError("timestamp sin zona horaria en la base")
    return dt.astimezone(UTC)


@dataclass(frozen=True)
class _Last:
    size_system: str
    size_us: str | None
    list_price: int
    sale_price: int
    currency: str
    in_stock: bool
    seller_id: str | None
    promo_tags: str


def _same(last: _Last, s: PriceSnapshot) -> bool:
    """¿El snapshot nuevo es igual al último? stock_qty a solas no cuenta como cambio."""
    return (
        last.size_us == fmt_size(s.size.size_us)
        and last.list_price == s.list_price
        and last.sale_price == s.sale_price
        and last.in_stock == s.in_stock
        and last.seller_id == s.seller_id
        and last.promo_tags == norm_json(s.promo_tags)
    )


def _load_json(value: Any) -> Any:
    """jsonb llega como dict (psycopg); en SQLite, como texto."""
    if value is None or not isinstance(value, str):
        return value
    return json.loads(value)


class SqlStorage(ABC):
    """Lógica común. Las subclases implementan el acceso al motor."""

    # Postgres agrega `FOR UPDATE SKIP LOCKED` al tomar capturas: un `captures --process` local y
    # el tick de la nube nunca procesan la misma fila. SQLite no lo necesita (un solo proceso).
    _LOCK_CLAUSE = ""

    # ---------- primitivas del motor ----------

    @abstractmethod
    def _execute(self, sql: str, params: Sequence[Any] = ()) -> Any: ...

    @abstractmethod
    def _executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> None: ...

    @abstractmethod
    def _tx(self) -> AbstractContextManager[Any]: ...

    @abstractmethod
    def _ts(self, ts: datetime) -> Any:
        """Fecha UTC tal como la guarda el motor."""

    @abstractmethod
    def _json(self, obj: Any) -> Any: ...

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def init_schema(self) -> None: ...

    @abstractmethod
    def db_size_bytes(self) -> int: ...

    def _one(self, sql: str, params: Sequence[Any] = ()) -> Row | None:
        row: Row | None = self._execute(sql, params).fetchone()
        return row

    def _all(self, sql: str, params: Sequence[Any] = ()) -> list[Row]:
        return list(self._execute(sql, params).fetchall())

    def _iter(self, sql: str, params: Sequence[Any] = ()) -> Iterator[Row]:
        yield from self._execute(sql, params)

    # ---------- catálogos ----------

    def sync_models(self, models: list[TrackedModel]) -> None:
        with self._tx():
            for m in models:
                self._execute(
                    """INSERT INTO models(name, brand, style_codes, successor_of) VALUES (?,?,?,?)
                       ON CONFLICT(name) DO UPDATE SET brand=excluded.brand,
                         style_codes=excluded.style_codes, successor_of=excluded.successor_of""",
                    (m.name, m.brand, json.dumps(m.style_codes), m.successor_of),
                )
            # vincular listings existentes cuyo código ahora está en algún modelo
            for m in models:
                for code in m.style_codes:
                    self._link_code(code, m.name)
            # un código que salió de tracked.yaml (o pasó a otro modelo) no queda colgado del viejo
            tracked = [c for m in models for c in m.style_codes]
            marks = ",".join("?" * len(tracked)) or "NULL"
            self._execute(
                f"""UPDATE listings SET model_id=NULL, status='unmapped'
                    WHERE model_id IS NOT NULL
                      AND (style_code IS NULL OR style_code NOT IN ({marks}))""",
                tracked,
            )

    def sync_stores(self, stores: dict[str, StoreConfig]) -> None:
        with self._tx():
            for key, s in stores.items():
                self._execute(
                    """INSERT INTO stores(key, name, platform, base_url, kind) VALUES (?,?,?,?,?)
                       ON CONFLICT(key) DO UPDATE SET name=excluded.name,
                         platform=excluded.platform,
                         base_url=excluded.base_url, kind=excluded.kind""",
                    (key, s.name, s.platform, s.base_url, s.kind.value),
                )

    def _store_id(self, key: str) -> int:
        row = self._one("SELECT id FROM stores WHERE key = ?", (key,))
        if row is None:
            raise KeyError(f"tienda desconocida: {key} (¿corriste init-db?)")
        return int(row["id"])

    def _model_id(self, name: str | None) -> int | None:
        if name is None:
            return None
        row = self._one("SELECT id FROM models WHERE name = ?", (name,))
        if row is None:
            raise KeyError(f"modelo desconocido en la base: {name} (¿corriste init-db?)")
        return int(row["id"])

    # ---------- corridas ----------

    def start_run(self, store: str, ts: datetime) -> int:
        with self._tx():
            row = self._one(
                "INSERT INTO runs(store_id, started_at) VALUES (?, ?) RETURNING id",
                (self._store_id(store), self._ts(ts)),
            )
        assert row is not None
        return int(row["id"])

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
        with self._tx():
            self._execute(
                """UPDATE runs SET finished_at=?, status=?, n_listings=?, n_snapshots=?,
                   n_requests=?, error=?, report=? WHERE id=?""",
                (
                    self._ts(ts),
                    status.value,
                    n_listings,
                    n_snapshots,
                    n_requests,
                    error,
                    self._json(payload),
                    run_id,
                ),
            )

    def last_run_started(self, store: str) -> datetime | None:
        """Inicio de la última corrida que llegó a hablar con la tienda (incluye blocked).
        No cuenta errores locales sin requests (p. ej. config o Chrome que no abrió)."""
        row = self._one(
            """SELECT max(r.started_at) AS last FROM runs r JOIN stores s ON s.id = r.store_id
               WHERE s.key = ? AND (r.n_requests > 0 OR r.status = 'blocked'
                                    OR r.status IS NULL)""",
            (store,),
        )
        return as_utc(row["last"]) if row else None

    def _run_row(self, r: Row) -> RunRow:
        return RunRow(
            id=r["id"],
            store=r["store"],
            started_at=as_utc(r["started_at"]) or datetime.now(UTC),
            finished_at=as_utc(r["finished_at"]),
            status=r["status"],
            n_listings=r["n_listings"],
            n_snapshots=r["n_snapshots"],
            n_requests=r["n_requests"],
            error=r["error"],
        )

    def last_runs(self, limit: int = 20) -> list[RunRow]:
        rows = self._all(
            """SELECT r.*, s.key AS store FROM runs r JOIN stores s ON s.id = r.store_id
               ORDER BY r.id DESC LIMIT ?""",
            (limit,),
        )
        return [self._run_row(r) for r in rows]

    def abandon_stale_runs(self, older_than: datetime, now: datetime) -> list[int]:
        """Corridas sin terminar que arrancaron antes de `older_than`: quedan `abandoned`."""
        with self._tx():
            rows = self._all(
                """UPDATE runs SET finished_at = ?, status = 'abandoned',
                       error = 'sin terminar: el proceso murió o la Mac se durmió en el medio'
                   WHERE finished_at IS NULL AND started_at < ? RETURNING id""",
                (self._ts(now), self._ts(older_than)),
            )
        return sorted(int(r["id"]) for r in rows)

    def recent_runs(self, store: str, n: int) -> list[RunRow]:
        """Las últimas `n` corridas terminadas de una tienda, de la más nueva a la más vieja."""
        rows = self._all(
            """SELECT r.*, s.key AS store FROM runs r JOIN stores s ON s.id = r.store_id
               WHERE s.key = ? AND r.finished_at IS NOT NULL ORDER BY r.started_at DESC LIMIT ?""",
            (store, n),
        )
        return [self._run_row(r) for r in rows]

    def ensure_connection(self) -> bool:
        """Reabre la conexión si se cortó. Devuelve True si tuvo que reabrir."""
        return False

    def runs_since(self, since: datetime) -> list[RunRow]:
        rows = self._all(
            """SELECT r.*, s.key AS store FROM runs r JOIN stores s ON s.id = r.store_id
               WHERE r.started_at >= ? ORDER BY r.id""",
            (self._ts(since),),
        )
        return [self._run_row(r) for r in rows]

    def last_ok_run(self, store: str) -> datetime | None:
        row = self._one(
            """SELECT max(r.started_at) AS last FROM runs r JOIN stores s ON s.id = r.store_id
               WHERE s.key = ? AND r.status = 'ok'""",
            (store,),
        )
        return as_utc(row["last"]) if row else None

    # ---------- listings y snapshots ----------

    def upsert_listing(self, listing: Listing, ts: datetime) -> int:
        store_id = self._store_id(listing.store)
        model_id = self._model_id(listing.model_name)
        unlinked = self._unlinked_reason(listing.style_code)
        with self._tx():
            row = self._one(
                """INSERT INTO listings(store_id, model_id, url, store_product_id, style_code,
                       title, brand, status, suggested_model, suggested_new_model, color_name,
                       first_seen, last_seen)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(store_id, store_product_id) DO UPDATE SET
                       url=excluded.url, title=excluded.title, brand=excluded.brand,
                       style_code=COALESCE(excluded.style_code, listings.style_code),
                       model_id=COALESCE(excluded.model_id, listings.model_id),
                       status=CASE WHEN COALESCE(excluded.model_id, listings.model_id) IS NULL
                                   THEN 'unmapped' ELSE 'mapped' END,
                       suggested_model=COALESCE(excluded.suggested_model, listings.suggested_model),
                       suggested_new_model=excluded.suggested_new_model,
                       color_name=COALESCE(excluded.color_name, listings.color_name),
                       last_seen=excluded.last_seen
                   RETURNING id""",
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
                    listing.suggested_new_model,
                    listing.color_name,
                    self._ts(ts),
                    self._ts(ts),
                ),
            )
            assert row is not None
            if unlinked is not None:  # código desvinculado: gana sobre tracked.yaml
                self._execute(
                    """UPDATE listings SET model_id=NULL, status='unmapped', unmapped_reason=?
                       WHERE id=?""",
                    (unlinked, row["id"]),
                )
        return int(row["id"])

    def _last_by_size(self, listing_id: int) -> dict[str, _Last]:
        rows = self._all(
            """SELECT p.size_raw, p.size_system, p.size_us, p.list_price, p.sale_price,
                      p.currency, p.in_stock, p.seller_id, p.promo_tags
               FROM price_snapshots p
               WHERE p.listing_id = ? AND p.id = (
                   SELECT max(p2.id) FROM price_snapshots p2
                   WHERE p2.listing_id = p.listing_id AND p2.size_raw = p.size_raw)""",
            (listing_id,),
        )
        return {
            r["size_raw"]: _Last(
                size_system=r["size_system"],
                size_us=r["size_us"],
                list_price=r["list_price"],
                sale_price=r["sale_price"],
                currency=r["currency"],
                in_stock=bool(r["in_stock"]),
                seller_id=r["seller_id"],
                promo_tags=norm_json(r["promo_tags"]),
            )
            for r in rows
        }

    def insert_snapshots(
        self,
        listing_id: int,
        run_id: int,
        snaps: list[PriceSnapshot],
        ts: datetime,
        *,
        source: str = "collector",
        mark_missing: bool = True,
    ) -> SnapshotWrite:
        """Registra la observación e inserta solo los talles que cambiaron.

        Un talle que estaba con stock y ya no aparece (o el listing devolvió `[]` porque
        desapareció) se registra como `in_stock = false` con los últimos precios conocidos.
        `mark_missing=False` lo evita: una captura manual sin talles visibles no dice nada del
        stock. El `*` (precio sin talle) nunca se marca: no es un talle que desaparezca.
        `source` es 'collector' o 'manual_capture'.
        """
        last = self._last_by_size(listing_id)
        seen = {s.size.size_raw for s in snaps}
        rows: list[tuple[Any, ...]] = []
        unchanged = 0
        for s in snaps:
            prev = last.get(s.size.size_raw)
            if prev is not None and _same(prev, s):
                unchanged += 1
                continue
            rows.append(
                (
                    self._ts(s.ts),
                    run_id,
                    listing_id,
                    s.size.size_raw,
                    s.size.size_system.value,
                    fmt_size(s.size.size_us),
                    s.list_price,
                    s.sale_price,
                    s.currency,
                    s.in_stock,
                    s.stock_qty,
                    s.seller_id,
                    self._json(s.promo_tags),
                    source,
                    s.raw_ref,
                )
            )
        gone = 0
        for size_raw, prev in sorted(last.items()):
            if not mark_missing or size_raw in seen or size_raw == NO_SIZE_RAW or not prev.in_stock:
                continue
            gone += 1
            rows.append(
                (
                    self._ts(ts),
                    run_id,
                    listing_id,
                    size_raw,
                    prev.size_system,
                    prev.size_us,
                    prev.list_price,
                    prev.sale_price,
                    prev.currency,
                    False,
                    None,
                    prev.seller_id,
                    self._json(json.loads(prev.promo_tags)),
                    source,
                    None,
                )
            )
        with self._tx():
            self._execute(
                "INSERT INTO observations(run_id, listing_id, ts, n_sizes) VALUES (?,?,?,?)",
                (run_id, listing_id, self._ts(ts), len(snaps)),
            )
            if rows:
                self._executemany(
                    """INSERT INTO price_snapshots(ts, run_id, listing_id, size_raw, size_system,
                           size_us, list_price, sale_price, currency, in_stock, stock_qty,
                           seller_id, promo_tags, source, raw_ref)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    rows,
                )
        return SnapshotWrite(inserted=len(rows), unchanged=unchanged, gone=gone)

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
                    color_name=r["color_name"],
                    suggested_new_model=r["suggested_new_model"],
                    unmapped_reason=r["unmapped_reason"],
                ),
            )
            for r in self._all(sql + " ORDER BY l.id", params)
        ]

    def unmapped_since(self, since: datetime) -> list[StoredListing]:
        ids = {
            r["id"]
            for r in self._all(
                "SELECT id FROM listings WHERE status = 'unmapped' AND first_seen >= ?",
                (self._ts(since),),
            )
        }
        return [x for x in self.listings() if x.id in ids]

    def snapshots_since(self, since: datetime) -> int:
        row = self._one(
            "SELECT count(*) AS n FROM price_snapshots WHERE ts >= ?", (self._ts(since),)
        )
        return int(row["n"]) if row else 0

    # ---------- mapeo manual ----------

    def _link_code(self, code: str, model_name: str) -> int:
        if self._unlinked_reason(code) is not None:
            return 0
        model_id = self._model_id(model_name)
        cur = self._execute(
            """UPDATE listings SET model_id=?, status='mapped', unmapped_reason=NULL
               WHERE style_code=? AND (model_id IS NULL OR model_id != ?)""",
            (model_id, code, model_id),
        )
        return int(cur.rowcount)

    # ---------- códigos desvinculados (red de seguridad por género) ----------

    def _unlinked_reason(self, code: str | None) -> str | None:
        if code is None:
            return None
        row = self._one("SELECT reason FROM unlinked_codes WHERE style_code = ?", (code,))
        return None if row is None else str(row["reason"])

    def unlink_code(self, code: str, model_name: str, reason: str, ts: datetime) -> bool:
        """Desvincula el código de su modelo en todas las tiendas. True si es nuevo."""
        with self._tx():
            row = self._one(
                """INSERT INTO unlinked_codes(style_code, model_name, reason, created_at)
                   VALUES (?,?,?,?) ON CONFLICT(style_code) DO NOTHING RETURNING style_code""",
                (code, model_name, reason, self._ts(ts)),
            )
            self._execute(
                """UPDATE listings SET model_id=NULL, status='unmapped', unmapped_reason=?
                   WHERE style_code=?""",
                (reason, code),
            )
        return row is not None

    def relink_code(self, code: str, model_name: str) -> bool:
        """Deshace `unlink_code` (la página propia volvió a decir hombre/unisex)."""
        with self._tx():
            cur = self._execute("DELETE FROM unlinked_codes WHERE style_code = ?", (code,))
            if not cur.rowcount:
                return False
            self._link_code(code, model_name)
        return True

    def unlinked_codes(self, since: datetime | None = None) -> list[UnlinkedCode]:
        sql = "SELECT * FROM unlinked_codes"
        params: tuple[str, ...] = ()
        if since is not None:
            sql += " WHERE created_at >= ?"
            params = (self._ts(since),)
        return [
            UnlinkedCode(
                r["style_code"],
                r["model_name"],
                r["reason"],
                as_utc(r["created_at"]) or datetime.now(UTC),
            )
            for r in self._all(sql + " ORDER BY style_code", params)
        ]

    # ---------- reglas de ofertas y alertas (Fase 5) ----------

    def rule_points(self) -> list[RulePoint]:
        """Todos los snapshots de listings mapeados, en orden. La base es chica (plan Free); si
        crece, acotar a la ventana más larga de las reglas."""
        rows = self._all(
            """SELECT p.listing_id, p.id AS snapshot_id, p.ts, p.size_raw, p.size_us,
                      p.list_price, p.sale_price, p.in_stock, l.style_code, l.color_name, l.url,
                      l.last_seen, s.key AS store, s.kind AS store_kind, m.name AS model_name,
                      m.brand
               FROM price_snapshots p
               JOIN listings l ON l.id = p.listing_id
               JOIN stores s ON s.id = l.store_id
               JOIN models m ON m.id = l.model_id
               WHERE l.status = 'mapped'
               ORDER BY p.ts, p.id"""
        )
        return [
            RulePoint(
                listing_id=int(r["listing_id"]),
                snapshot_id=int(r["snapshot_id"]),
                ts=as_utc(r["ts"]) or datetime.now(UTC),
                store=r["store"],
                store_kind=r["store_kind"],
                url=r["url"],
                style_code=r["style_code"],
                color_name=r["color_name"],
                model_name=r["model_name"],
                brand=r["brand"],
                last_seen=as_utc(r["last_seen"]) or datetime.now(UTC),
                size_raw=r["size_raw"],
                size_us=None if r["size_us"] is None else str(r["size_us"]),
                list_price=int(r["list_price"]),
                sale_price=int(r["sale_price"]),
                in_stock=bool(r["in_stock"]),
            )
            for r in rows
        ]

    def reference_rows(self) -> list[ReferenceRow]:
        return [
            ReferenceRow(
                style_code=r["style_code"],
                ts=as_utc(r["ts"]) or datetime.now(UTC),
                reference_price=int(r["reference_price"]),
                source=r["source"],
                age_days=int(r["age_days"] or 0),
            )
            for r in self._all("SELECT * FROM reference_prices WHERE reference_price IS NOT NULL")
        ]

    def alerts(self, *, since: datetime | None = None, open_only: bool = False) -> list[AlertRow]:
        sql = "SELECT * FROM alerts WHERE 1 = 1"
        params: list[Any] = []
        if since is not None:
            sql += " AND created_at >= ?"
            params.append(self._ts(since))
        if open_only:
            sql += " AND closed_at IS NULL"
        return [
            AlertRow(
                id=int(r["id"]),
                created_at=as_utc(r["created_at"]) or datetime.now(UTC),
                akey=r["akey"],
                model_name=r["model_name"],
                size_us=r["size_us"],
                style_code=r["style_code"],
                color_name=r["color_name"],
                rules=[x for x in (r["rules"] or "").split(",") if x],
                flags=[x for x in (r["flags"] or "").split(",") if x],
                sale_price=int(r["sale_price"]),
                list_price=int(r["list_price"]),
                reference_price=None if r["reference_price"] is None else int(r["reference_price"]),
                reference_source=r["reference_source"],
                price_since=as_utc(r["price_since"]) or datetime.now(UTC),
                stores=json.loads(r["stores"]),
                details=json.loads(r["details"] or "{}"),
                sent_at=as_utc(r["sent_at"]),
                closed_at=as_utc(r["closed_at"]),
            )
            for r in self._all(sql + " ORDER BY id", params)
        ]

    def insert_alert(self, alert: AlertRow) -> int:
        with self._tx():
            row = self._one(
                """INSERT INTO alerts(created_at, akey, model_name, size_us, style_code, color_name,
                       rules, flags, sale_price, list_price, reference_price, reference_source,
                       price_since, stores, details, sent_at, closed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id""",
                (
                    self._ts(alert.created_at),
                    alert.akey,
                    alert.model_name,
                    alert.size_us,
                    alert.style_code,
                    alert.color_name,
                    ",".join(alert.rules),
                    ",".join(alert.flags) or None,
                    alert.sale_price,
                    alert.list_price,
                    alert.reference_price,
                    alert.reference_source,
                    self._ts(alert.price_since),
                    json.dumps(alert.stores, ensure_ascii=False, sort_keys=True),
                    json.dumps(alert.details, ensure_ascii=False, sort_keys=True),
                    self._ts(alert.sent_at) if alert.sent_at else None,
                    self._ts(alert.closed_at) if alert.closed_at else None,
                ),
            )
        assert row is not None
        alert.id = int(row["id"])
        return alert.id

    def close_alerts(self, ids: list[int], ts: datetime) -> None:
        with self._tx():
            for i in ids:
                self._execute(
                    "UPDATE alerts SET closed_at = ? WHERE id = ? AND closed_at IS NULL",
                    (self._ts(ts), i),
                )

    def mark_alerts_sent(self, ids: list[int], ts: datetime) -> None:
        with self._tx():
            for i in ids:
                self._execute("UPDATE alerts SET sent_at = ? WHERE id = ?", (self._ts(ts), i))

    # ---------- variantes nuevas (excluidas por exclude_terms) ----------

    def variant_listings(self) -> list[VariantRow]:
        """Listings sin mapear con `suggested_new_model`, con la lista de su último snapshot."""
        rows = self._all(
            """SELECT l.suggested_new_model, l.style_code, l.title, l.color_name, l.first_seen,
                      s.key AS store,
                      (SELECT ps.list_price FROM price_snapshots ps WHERE ps.listing_id = l.id
                       ORDER BY ps.ts DESC, ps.id DESC LIMIT 1) AS list_price
               FROM listings l JOIN stores s ON s.id = l.store_id
               WHERE l.status = 'unmapped' AND l.suggested_new_model IS NOT NULL
               ORDER BY l.suggested_new_model, l.style_code"""
        )
        return [
            VariantRow(
                suggested_new_model=r["suggested_new_model"],
                store=r["store"],
                style_code=r["style_code"],
                title=r["title"],
                color_name=r["color_name"],
                first_seen=as_utc(r["first_seen"]) or datetime.now(UTC),
                list_price=None if r["list_price"] is None else int(r["list_price"]),
            )
            for r in rows
        ]

    def map_code(self, code: str, model_name: str) -> int:
        """Vincula todos los listings con ese código al modelo. Devuelve cuántos cambió."""
        with self._tx():
            return self._link_code(code, model_name)

    # ---------- estado chico (kv) ----------

    def kv_get(self, key: str) -> str | None:
        row = self._one("SELECT value FROM kv WHERE key = ?", (key,))
        return None if row is None else str(row["value"])

    def kv_set(self, key: str, value: str, ts: datetime) -> None:
        with self._tx():
            self._execute(
                """INSERT INTO kv(key, value, updated_at) VALUES (?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                     updated_at=excluded.updated_at""",
                (key, value, self._ts(ts)),
            )

    # ---------- capturas manuales (manual_captures) ----------

    def _capture_row(self, r: Row) -> CaptureRow:
        return CaptureRow(
            id=int(r["id"]),
            received_at=as_utc(r["received_at"]) or datetime.now(UTC),
            url=r["url"],
            style_code=r["style_code"],
            payload=_load_json(r["payload"]),
            script_version=r["script_version"],
            status=r["status"],
            processed_at=as_utc(r["processed_at"]),
            run_id=r["run_id"],
            n_snapshots=r["n_snapshots"],
            sale_price=r["sale_price"],
            list_price=r["list_price"],
            my_size=r["my_size"],
            error=r["error"],
            raw_ref=r["raw_ref"],
            model_name=r["model_name"] if "model_name" in r.keys() else None,  # noqa: SIM118 (sqlite3.Row: `in` mira valores)
        )

    def insert_capture(
        self,
        url: str,
        style_code: str,
        payload: dict[str, Any],
        script_version: str,
        ts: datetime,
    ) -> int:
        """Lo que hace el userscript vía la Data API. Acá: tests y pruebas locales."""
        with self._tx():
            row = self._one(
                """INSERT INTO manual_captures(received_at, url, style_code, payload,
                       script_version) VALUES (?,?,?,?,?) RETURNING id""",
                (self._ts(ts), url, style_code, self._json(payload), script_version),
            )
        assert row is not None
        return int(row["id"])

    def claim_captures(
        self, now: datetime, *, limit: int = 50, stale: timedelta = timedelta(minutes=30)
    ) -> list[CaptureRow]:
        """Toma las pendientes (y las `processing` abandonadas por un tick que murió)."""
        with self._tx():
            rows = self._all(
                f"""UPDATE manual_captures SET status = 'processing', claimed_at = ?
                    WHERE id IN (
                        SELECT id FROM manual_captures
                        WHERE status = 'pending' OR (status = 'processing' AND claimed_at < ?)
                        ORDER BY id LIMIT ?{self._LOCK_CLAUSE})
                    RETURNING *""",
                (self._ts(now), self._ts(now - stale), limit),
            )
        return sorted((self._capture_row(r) for r in rows), key=lambda c: c.id)

    def finish_capture(
        self,
        capture_id: int,
        ts: datetime,
        status: CaptureStatus,
        *,
        run_id: int | None = None,
        n_snapshots: int | None = None,
        sale_price: int | None = None,
        list_price: int | None = None,
        my_size: str | None = None,
        error: str | None = None,
        raw_ref: str | None = None,
        keep_payload: bool = False,
    ) -> None:
        """Cierra una captura. Salvo `keep_payload`, borra el payload: el crudo va a bronze."""
        with self._tx():
            self._execute(
                """UPDATE manual_captures SET status=?, processed_at=?, run_id=?, n_snapshots=?,
                       sale_price=?, list_price=?, my_size=?, error=?, raw_ref=?,
                       payload = CASE WHEN ? THEN payload ELSE NULL END
                   WHERE id=?""",
                (
                    status,
                    self._ts(ts),
                    run_id,
                    n_snapshots,
                    sale_price,
                    list_price,
                    my_size,
                    error,
                    raw_ref,
                    keep_payload,
                    capture_id,
                ),
            )

    def duplicate_capture(
        self, capture: CaptureRow, sale_price: int, list_price: int, window: timedelta
    ) -> int | None:
        """Id de una captura ya procesada de la misma URL y precio en los `window` anteriores."""
        row = self._one(
            """SELECT id FROM manual_captures
               WHERE url = ? AND status = 'processed' AND id <> ?
                 AND received_at >= ? AND received_at <= ?
                 AND sale_price = ? AND list_price = ?
               ORDER BY id DESC LIMIT 1""",
            (
                capture.url,
                capture.id,
                self._ts(capture.received_at - window),
                self._ts(capture.received_at),
                sale_price,
                list_price,
            ),
        )
        return None if row is None else int(row["id"])

    def captures(self, *, limit: int = 20, status: str | None = None) -> list[CaptureRow]:
        sql = """SELECT c.*, m.name AS model_name FROM manual_captures c
                 LEFT JOIN listings l ON l.style_code = c.style_code
                      AND l.store_id = (SELECT id FROM stores WHERE key = 'adidas_manual')
                 LEFT JOIN models m ON m.id = l.model_id"""
        params: list[Any] = []
        if status:
            sql += " WHERE c.status = ?"
            params.append(status)
        sql += " ORDER BY c.id DESC LIMIT ?"
        params.append(limit)
        return [self._capture_row(r) for r in self._all(sql, params)]

    def capture_stats(self, since: datetime) -> CaptureStats:
        by_status = {
            r["status"]: int(r["n"])
            for r in self._all(
                """SELECT status, count(*) AS n FROM manual_captures
                   WHERE received_at >= ? GROUP BY status""",
                (self._ts(since),),
            )
        }
        row = self._one(
            """SELECT min(received_at) AS oldest FROM manual_captures
               WHERE status IN ('pending', 'processing')"""
        )
        return CaptureStats(by_status, as_utc(row["oldest"]) if row else None)

    def captured_codes(self) -> dict[str, datetime]:
        """Última captura procesada de la página propia de cada código."""
        rows = self._all(
            """SELECT style_code, max(received_at) AS ts FROM manual_captures
               WHERE status = 'processed' AND style_code IS NOT NULL GROUP BY style_code"""
        )
        return {r["style_code"]: ts for r in rows if (ts := as_utc(r["ts"])) is not None}

    def capture_urls(self) -> dict[str, str]:
        """URL de adidas.com.ar por modelo, de las capturas (el listing visto más recientemente).
        La usan los empujones cuando el modelo no tiene `adidas_url` en tracked.yaml."""
        rows = self._all(
            """SELECT m.name, l.url FROM listings l
               JOIN stores s ON s.id = l.store_id
               JOIN models m ON m.id = l.model_id
               WHERE s.key = 'adidas_manual' AND l.status = 'mapped'
               ORDER BY l.last_seen, l.id"""
        )
        return {r["name"]: r["url"] for r in rows}

    def last_capture_by_model(self) -> dict[str, datetime]:
        """Última vez que se capturó cada modelo (por observations: los snapshots son cambios)."""
        rows = self._all(
            """SELECT m.name, max(o.ts) AS ts FROM observations o
               JOIN listings l ON l.id = o.listing_id
               JOIN stores s ON s.id = l.store_id
               JOIN models m ON m.id = l.model_id
               WHERE s.key = 'adidas_manual' GROUP BY m.name"""
        )
        return {r["name"]: ts for r in rows if (ts := as_utc(r["ts"])) is not None}

    def purge_capture_payloads(self, older_than: datetime) -> int:
        """Borra el payload de capturas con error o rechazadas que ya no hacen falta para debug."""
        with self._tx():
            cur = self._execute(
                """UPDATE manual_captures SET payload = NULL
                   WHERE payload IS NOT NULL AND status IN ('rejected', 'error')
                     AND received_at < ?""",
                (self._ts(older_than),),
            )
        return int(cur.rowcount)

    # ---------- consultas ----------

    def history(
        self,
        model_name: str,
        *,
        size_us: str | None = None,
        store: str | None = None,
        limit: int = 200,
    ) -> list[HistoryRow]:
        sql = """SELECT p.ts, s.key AS store, l.style_code, l.title, l.color_name,
                        p.size_raw, p.size_system,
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
                ts=as_utc(r["ts"]) or datetime.now(UTC),
                store=r["store"],
                style_code=r["style_code"],
                title=r["title"],
                size_raw=r["size_raw"],
                color_name=r["color_name"],
                size_system=r["size_system"],
                size_us=r["size_us"],
                list_price=r["list_price"],
                sale_price=r["sale_price"],
                in_stock=bool(r["in_stock"]),
                stock_qty=r["stock_qty"],
            )
            for r in self._all(sql, params)
        ]
