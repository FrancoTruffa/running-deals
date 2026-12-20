"""Piezas comunes a los collectors: producto parseado y clasificación por código.

La clasificación es la misma para todas las plataformas (VTEX, SFCC):
- código de artículo en `style_codes` -> `mapped` (solo por código, nunca por nombre);
- si no, descartado si no es de hombre/unisex, es de otra marca o el título no contiene todas las
  palabras del término de búsqueda;
- si el título contiene un `exclude_terms` (una variante: Woven, ATR, SE…), no se descarta en
  silencio: `unmapped` con `suggested_model` = otro modelo trackeado que lo cubra, o si no hay
  ninguno, con `suggested_new_model` (ej. "adidas Adizero Evo SL Woven"). Los modelos nuevos no se
  crean solos: se suman con `add-model`;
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


# Sinónimos en títulos de tiendas: Newsport publica el Evo SL ATR como "Evo Sl All Terrain"
# (HQ3301, 2026-12-19), y sin esto se sugería el Evo SL común.
TITLE_ALIASES = {"all terrain": "atr"}


def norm_title(s: str) -> str:
    """`norm_text` de un título, con los sinónimos de TITLE_ALIASES aplicados."""
    t = f" {norm_text(s)} "
    for k, v in TITLE_ALIASES.items():
        t = t.replace(f" {k} ", f" {v} ")
    return t.strip()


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

    title = norm_title(parsed.title)
    who = f"{parsed.style_code or parsed.raw_code} «{parsed.title}»"
    if parsed.genders and not (set(parsed.genders) & MEN_GENDERS):
        return None, f"{who}: no es de hombre ({', '.join(parsed.genders)})"
    if parsed.brand and parsed.brand != search_model.brand:
        return None, f"{who}: otra marca ({parsed.brand})"
    if not all(w in title for w in norm_text(search_term).split()):
        return None, f"{who}: el título no contiene «{search_term}»"
    for term in search_model.exclude_terms:
        if norm_text(term) in title:
            other = covering_model(tracked, title, brand=search_model.brand, skip=search_model)
            if other is not None:
                return _listing(parsed, store, None, ListingStatus.UNMAPPED, other.name), None
            variant = variant_name(search_model, term)
            return _listing(parsed, store, None, ListingStatus.UNMAPPED, None, variant), None
    return _listing(parsed, store, None, ListingStatus.UNMAPPED, search_model.name), None


# Cómo se nombra una variante a partir del término excluido. El resto: palabras cortas en
# mayúsculas (ATR, SE, EXO) y las demás capitalizadas.
VARIANT_LABELS = {"wove": "Woven", "woven": "Woven", "tejida": "Woven", "tejidas": "Woven"}


def variant_name(model: TrackedModel, term: str) -> str:
    """'adidas Adizero Evo SL' + 'tejidas' -> 'adidas Adizero Evo SL Woven' (una sugerencia)."""
    own = set(norm_text(model.name).split())
    words = [w for w in norm_text(term).split() if w not in own]
    label = " ".join(
        VARIANT_LABELS.get(w, w.upper() if len(w) <= 3 and w.isalpha() else w.capitalize())
        for w in words
    )
    return f"{model.name} {label}" if label else model.name


def covering_model(
    tracked: TrackedConfig, title: str, *, brand: str, skip: TrackedModel | None = None
) -> TrackedModel | None:
    """El modelo trackeado cuya búsqueda cubre este título (todas las palabras de algún término y
    ninguno de sus `exclude_terms`). Si hay varios, el del término más largo (el más específico)."""
    t = norm_title(title)
    best: tuple[int, TrackedModel] | None = None
    for m in tracked.models:
        if m is skip or m.brand != brand:
            continue
        if any(norm_text(x) in t for x in m.exclude_terms):
            continue
        for term in m.search_terms:
            words = norm_text(term).split()
            if all(w in t for w in words) and (best is None or len(words) > best[0]):
                best = (len(words), m)
    return best[1] if best else None


def excluded_variant(tracked: TrackedConfig, title: str, *, brand: str) -> str | None:
    """Sin término de búsqueda (captura de adidas): si el título es de un modelo trackeado pero
    cae en un `exclude_terms` y ningún otro modelo lo cubre, el nombre de la variante."""
    t = norm_title(title)
    for m in tracked.models:
        if m.brand != brand:
            continue
        if not any(all(w in t for w in norm_text(x).split()) for x in m.search_terms):
            continue
        term = next((x for x in m.exclude_terms if norm_text(x) in t), None)
        if term is not None and covering_model(tracked, title, brand=brand) is None:
            return variant_name(m, term)
    return None


def _listing(
    p: ParsedProduct,
    store: str,
    model: str | None,
    status: ListingStatus,
    suggested: str | None,
    suggested_new: str | None = None,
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
        suggested_new_model=suggested_new,
    )
