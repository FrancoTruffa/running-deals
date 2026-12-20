"""Procesa las filas pendientes de `manual_captures` (lo corre cada tick de la nube).

Un run de `adidas_manual` por lote. Por fila:
1. smoke test de `data-api-check` -> `rejected` ("prueba");
2. datos personales -> `rejected`, payload borrado, nada a bronze ni a debug;
3. payload fuera de la whitelist -> `rejected`, payload borrado (podría traer algo no previsto);
4. parseo (bloqueo, código, precio) -> `rejected` con el payload filtrado guardado para debug;
5. misma URL y precio ya procesada en los 10 min anteriores -> `duplicate`;
6. payload filtrado a bronze + listing + snapshots `manual_capture` -> `processed`. Red de
   seguridad: si la página propia de un código de tracked.yaml dice "mujer", el código se
   desvincula de su modelo en todas las tiendas (`unlinked_codes`; el heartbeat lo avisa).
Una fila que falla no frena el lote.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import structlog
from pydantic import ValidationError

from running_deals.capture.parse import (
    MY_SIZE_NOT_VISIBLE,
    STORE,
    CaptureRejected,
    CaptureResult,
    parse_capture,
    suggest_model,
)
from running_deals.capture.payload import CapturePayload, personal_data_reason
from running_deals.config import StoresConfig, TrackedConfig
from running_deals.domain import CollectorReport, Listing, ListingStatus, RunStatus, SizeSystem
from running_deals.sizing import SizeNormalizer
from running_deals.storage.base import CaptureRow, Storage
from running_deals.storage.raw import RawStore

log = structlog.get_logger()

DEDUP_WINDOW = timedelta(minutes=10)
KEEP_FAILED_PAYLOADS = timedelta(days=30)
SMOKE_TEST_VERSION = "smoke-test"
UNLINK_WOMEN = "género mujer"
UNLINK_REVIEW = "captura dice "  # + el modelo que dice la página (códigos de review_codes)


@dataclass
class CaptureBatch:
    run_id: int | None = None
    counts: Counter[str] = field(default_factory=Counter)
    n_snapshots: int = 0
    purged: int = 0
    issues: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def to_status(self) -> dict[str, Any]:
        return {"total": self.total, **dict(sorted(self.counts.items()))}


def _validation_summary(e: ValidationError) -> str:
    """Solo ubicación y tipo de cada error: nunca el valor (podría ser un dato personal)."""
    parts = [
        f"{'.'.join(str(x) for x in err['loc'])}: {err['type']}"
        for err in e.errors(include_input=False, include_url=False)[:5]
    ]
    return "payload fuera de la whitelist (" + "; ".join(parts) + ")"


def process_pending(
    storage: Storage,
    raw: RawStore,
    *,
    tracked: TrackedConfig,
    stores: StoresConfig,
    sizes: SizeNormalizer,
    now: datetime,
    limit: int = 50,
) -> CaptureBatch:
    batch = CaptureBatch(purged=storage.purge_capture_payloads(now - KEEP_FAILED_PAYLOADS))
    rows = storage.claim_captures(now, limit=limit)
    if not rows:
        return batch
    manual = stores.stores[STORE].manual
    size_system = manual.size_system if manual else SizeSystem.AR
    run_id = storage.start_run(STORE, now)
    batch.run_id = run_id
    report = CollectorReport()
    for seq, row in enumerate(rows, start=1):
        try:
            status = _one(
                storage, raw, row, run_id, seq, tracked, sizes, size_system, report, batch, now
            )
        except Exception as e:  # una fila rota no frena el lote
            log.exception("captura con error", capture_id=row.id)
            reason = f"{type(e).__name__}: {e}"[:300]
            storage.finish_capture(
                row.id, now, "error", run_id=run_id, error=reason, keep_payload=True
            )
            # a debug solo si pasó el filtro de datos personales
            if row.payload is not None and personal_data_reason(row.payload) is None:
                raw.save_debug(STORE, f"capture_{row.id}", json.dumps(row.payload), reason, now)
            report.notes.append(f"captura {row.id}: error {type(e).__name__}")
            status = "error"
        batch.counts[status] += 1
    batch.issues = report.size_issues
    n_listings = batch.counts["processed"] + batch.counts["duplicate"]
    storage.finish_run(
        run_id,
        now,
        RunStatus.PARTIAL if batch.counts["error"] else RunStatus.OK,
        n_listings=n_listings,
        n_snapshots=batch.n_snapshots,
        n_requests=0,
        error=None,
        report=report,
    )
    log.info("capturas procesadas", run_id=run_id, **batch.to_status())
    return batch


def _one(
    storage: Storage,
    raw: RawStore,
    row: CaptureRow,
    run_id: int,
    seq: int,
    tracked: TrackedConfig,
    sizes: SizeNormalizer,
    size_system: SizeSystem,
    report: CollectorReport,
    batch: CaptureBatch,
    now: datetime,
) -> str:
    def reject(reason: str, *, keep: bool, filtered: CapturePayload | None = None) -> str:
        """`keep`: el payload ya pasó la whitelist; se conserva (y va a debug) para revisar."""
        storage.finish_capture(
            row.id, now, "rejected", run_id=run_id, error=reason, keep_payload=keep
        )
        if keep and filtered is not None:
            body = json.dumps(filtered.filtered(), ensure_ascii=False, sort_keys=True)
            raw.save_debug(STORE, f"capture_{row.id}", body, reason, now)
        report.notes.append(f"captura {row.id} rechazada: {reason}")
        return "rejected"

    if row.script_version == SMOKE_TEST_VERSION:
        return reject("prueba (data-api-check)", keep=False)
    if row.payload is None:
        return reject("sin payload", keep=False)
    personal = personal_data_reason(row.payload)
    if personal:
        return reject(f"datos personales: {personal}", keep=False)
    try:
        payload = CapturePayload.model_validate(row.payload)
    except ValidationError as e:
        return reject(_validation_summary(e), keep=False)
    if payload.url != row.url or payload.style_code != row.style_code:
        return reject("la URL o el código del payload no coinciden con los de la fila", keep=False)
    try:
        result = parse_capture(
            payload, tracked=tracked, normalizer=sizes, size_system=size_system, ts=row.received_at
        )
    except CaptureRejected as e:
        return reject(str(e), keep=True, filtered=payload)
    report.size_issues.extend(result.issues)

    dup = storage.duplicate_capture(row, result.sale_price, result.list_price, DEDUP_WINDOW)
    if dup is not None:
        storage.finish_capture(
            row.id,
            now,
            "duplicate",
            run_id=run_id,
            sale_price=result.sale_price,
            list_price=result.list_price,
            my_size=result.my_size,
            error=f"igual a la captura {dup}",
        )
        return "duplicate"

    body = json.dumps(payload.filtered(), ensure_ascii=False, sort_keys=True)
    raw_ref = raw.save(STORE, run_id, seq, f"capture_{row.id}_{row.style_code}", body, now)
    snaps = [replace(s, raw_ref=raw_ref) for s in result.snapshots]
    listing = _gender_safety_net(storage, tracked, result, report, now)
    listing = _review_check(storage, tracked, result, listing, report, now)
    listing_id = storage.upsert_listing(listing, row.received_at)
    if listing.model_name is None:
        report.unmapped.append(listing)
    written = storage.insert_snapshots(
        listing_id,
        run_id,
        snaps,
        row.received_at,
        source="manual_capture",
        mark_missing=result.my_size != MY_SIZE_NOT_VISIBLE,
    )
    n_written = written.inserted
    # Otros colores del modelo que la página ya mostraba: un listing por código, snapshot `*`.
    # mark_missing=False: no dicen nada de los talles que ese color tenga de una captura propia.
    for other in result.colors:
        other_id = storage.upsert_listing(other.listing, row.received_at)
        if other.listing.model_name is None:
            report.unmapped.append(other.listing)
        n_written += storage.insert_snapshots(
            other_id,
            run_id,
            [replace(other.snapshot, raw_ref=raw_ref)],
            row.received_at,
            source="manual_capture",
            mark_missing=False,
        ).inserted
    batch.n_snapshots += n_written
    storage.finish_capture(
        row.id,
        now,
        "processed",
        run_id=run_id,
        n_snapshots=n_written,
        sale_price=result.sale_price,
        list_price=result.list_price,
        my_size=result.my_size,
        raw_ref=raw_ref,
    )
    return "processed"


def _review_check(
    storage: Storage,
    tracked: TrackedConfig,
    result: CaptureResult,
    listing: Listing,
    report: CollectorReport,
    now: datetime,
) -> Listing:
    """Códigos mapeados "a revisar" (`review_codes`): la página propia de adidas decide. Si su
    título es de otro modelo (o de una variante excluida), el código se desvincula en todas las
    tiendas y queda en el issue [revisar]; si es del mismo modelo, queda confirmado."""
    code = listing.style_code
    model = tracked.model_by_code().get(code) if code else None
    if code is None or model is None or code not in model.review_codes:
        return listing
    if listing.status != ListingStatus.MAPPED:  # ya desvinculado (p. ej. por género)
        return listing
    covering, variant = suggest_model(tracked, result.listing.title)
    other = variant or (covering if covering != model.name else None)
    if other is not None:
        reason = f"{UNLINK_REVIEW}{other}"
        if storage.unlink_code(code, model.name, reason, now):
            report.notes.append(f"{code} desvinculado de {model.name}: {reason}")
        return replace(listing, model_name=None, status=ListingStatus.UNMAPPED,
                       unmapped_reason=reason, suggested_model=covering)  # fmt: skip
    if covering == model.name:
        prev = next((u for u in storage.unlinked_codes() if u.style_code == code), None)
        if prev is not None and prev.reason.startswith(UNLINK_REVIEW):
            storage.relink_code(code, model.name)
        report.notes.append(f"{code} confirmado como {model.name} por la captura")
    return listing


def _gender_safety_net(
    storage: Storage,
    tracked: TrackedConfig,
    result: CaptureResult,
    report: CollectorReport,
    now: datetime,
) -> Listing:
    """Un código de tracked.yaml cuya página propia dice "mujer" se desvincula de su modelo en
    todas las tiendas (no participa en alertas; el heartbeat lo avisa). Si una captura posterior
    dice hombre/unisex, se vuelve a vincular."""
    listing = result.listing
    code = listing.style_code
    model = tracked.model_by_code().get(code) if code else None
    if code is None or model is None:
        return listing
    if result.gender == "women":
        if storage.unlink_code(code, model.name, UNLINK_WOMEN, now):
            report.notes.append(f"{code} desvinculado de {model.name}: {UNLINK_WOMEN}")
        return replace(
            listing,
            model_name=None,
            status=ListingStatus.UNMAPPED,
            unmapped_reason=UNLINK_WOMEN,
        )
    if result.gender == "men" and storage.relink_code(code, model.name):
        report.notes.append(f"{code} vuelto a vincular a {model.name} (la página dice hombre)")
    return listing
