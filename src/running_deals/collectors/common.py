"""Piezas comunes a los collectors: producto parseado y clasificación por código.

La clasificación es la misma para todas las plataformas (VTEX, SFCC):
- código de artículo en `style_codes` -> `mapped` (solo por código, nunca por nombre);
- si no, descartado si no es de hombre/unisex, es de otra marca, el título no contiene todas las
  palabras del término de búsqueda o contiene un `exclude_terms`;
- si no, `unmapped` con `suggested_model` = el modelo de la búsqueda.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field

from running_deals.config import TrackedConfig, TrackedModel
from running_deals.domain import Listing, ListingStatus, PriceSnapshot

MEN_GENDERS = {"hombre", "unisex"}


def norm_text(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return " ".join(s.lower().split())


@dataclass
class ParsedProduct:
    product_id: str
    style_code: str | None
    raw_code: str | None
    title: str
    brand: str | None
    url: str
    genders: list[str]
    color_name: str | None = None
    snapshots: list[PriceSnapshot] = field(default_factory=list)
    seller_conflicts: list[str] = field(default_factory=list)
    skipped_items: list[str] = field(default_factory=list)
    size_issues: list[str] = field(default_factory=list)


def classify(
    parsed: ParsedProduct,
    *,
    store: str,
    tracked: TrackedConfig,
    search_model: TrackedModel,
    search_term: str,
) -> tuple[Listing | None, str | None]:
    """Devuelve (listing, motivo_descartado). El match es solo por código de artículo."""
    by_code = tracked.model_by_code()
    model = by_code.get(parsed.style_code) if parsed.style_code else None
    if model is not None:
        return _listing(parsed, store, model.name, ListingStatus.MAPPED, None), None

    title = norm_text(parsed.title)
    who = f"{parsed.style_code or parsed.raw_code} «{parsed.title}»"
    if parsed.genders and not (set(parsed.genders) & MEN_GENDERS):
        return None, f"{who}: no es de hombre ({', '.join(parsed.genders)})"
    if parsed.brand and parsed.brand != search_model.brand:
        return None, f"{who}: otra marca ({parsed.brand})"
    if not all(w in title for w in norm_text(search_term).split()):
        return None, f"{who}: el título no contiene «{search_term}»"
    for term in search_model.exclude_terms:
        if norm_text(term) in title:
            return None, f"{who}: excluido por «{term}»"
    return _listing(parsed, store, None, ListingStatus.UNMAPPED, search_model.name), None


def _listing(
    p: ParsedProduct, store: str, model: str | None, status: ListingStatus, suggested: str | None
) -> Listing:
    return Listing(
        store=store,
        store_product_id=p.product_id,
        url=p.url,
        title=p.title,
        style_code=p.style_code,
        brand=p.brand,
        model_name=model,
        status=status,
        suggested_model=suggested,
        color_name=p.color_name,
    )
