"""Payload validado -> listing + snapshots de `adidas_manual`.

Única fuente de verdad del parseo (el userscript solo extrae materia prima). Clasificación **solo
por código** (no hay término de búsqueda). Talles por match directo de etiqueta (AR 43 / UK 10 /
US 10.5), igual que en el resto de las tiendas.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from running_deals.capture.payload import CapturePayload, EmbeddedColor
from running_deals.codes import normalize_code
from running_deals.collectors.common import covering_model, excluded_variant, norm_text
from running_deals.config import BrandTarget, TrackedConfig
from running_deals.domain import (
    NO_SIZE_RAW,
    Listing,
    ListingStatus,
    PriceSnapshot,
    SizeInfo,
    SizeSystem,
)
from running_deals.http.blocking import BLOCK_MARKERS
from running_deals.money import to_cents
from running_deals.sizing import SizeNormalizer, parse_number

STORE = "adidas_manual"
URL_RE = re.compile(r"^https://www\.adidas\.com\.ar/[^?#/]+(?:/[^?#/]+)*/([A-Z]{2}\d{4})\.html$")
SIZE_PREFIX_RE = re.compile(r"^(AR|US|UK|EU|CM)\s*(.+)$", re.IGNORECASE)
# adidas.com.ar: "43 (UK 10)" = etiqueta en el sistema de la tienda + equivalencia entre paréntesis
SIZE_COMBINED_RE = re.compile(r"^(.+?)\s*\(\s*(AR|US|UK|EU)\s*([^)]+?)\s*\)$", re.IGNORECASE)
NO_SIZES = NO_SIZE_RAW  # comodín de size_raw: sin talles (size_raw es NOT NULL)
# attribute_list.gender de adidas: M hombre, U unisex, W mujer, K/J/I chicos
NOT_MENS = {"w", "mujer", "women", "f", "k", "j", "i", "kids", "ninos"}
WOMENS = {"w", "mujer", "women", "f"}
MENS_OR_UNISEX = {"m", "hombre", "men", "u", "unisex"}

MY_SIZE_IN_STOCK = "con stock"
MY_SIZE_OUT = "sin stock"
MY_SIZE_ABSENT = "no está"
MY_SIZE_NOT_VISIBLE = "no visible"


class CaptureRejected(Exception):  # noqa: N818 (es un resultado, no un error del sistema)
    """La captura no se guarda (bloqueo, código inconsistente, sin precio, datos personales…)."""


@dataclass
class ColorResult:
    """Otro color del modelo visto en la página: un snapshot `*` (sin talles ni stock por talle)."""

    listing: Listing
    snapshot: PriceSnapshot


@dataclass
class CaptureResult:
    listing: Listing
    snapshots: list[PriceSnapshot]
    sale_price: int
    list_price: int
    my_size: str
    issues: list[str] = field(default_factory=list)
    colors: list[ColorResult] = field(default_factory=list)
    # género de la página propia: "women", "men" (hombre o unisex) o None si no lo dice
    gender: str | None = None


def url_code(url: str) -> str | None:
    m = URL_RE.match(url)
    return m.group(1) if m else None


def _first_price(*candidates: str | int | float | None) -> int | None:
    for c in candidates:
        if c is None or (isinstance(c, str) and not c.strip()):
            continue
        try:
            cents = to_cents(_clean_price(c))
        except ValueError:
            continue
        if cents > 0:
            return cents
    return None


# Primer número con forma de precio: '$ 219.999 Precio original -20%' -> '219.999' (el resto del
# texto, como el badge de descuento, no se mezcla con los dígitos).
PRICE_TOKEN_RE = re.compile(r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?")


def _clean_price(value: str | int | float) -> str | int | float:
    """'$ 499.999' / 'ARS 499.999,00' -> '499.999' (miles con punto, formato AR)."""
    if not isinstance(value, str):
        return value
    m = PRICE_TOKEN_RE.search(value)
    if m is None:
        return ""
    s = m.group(0)
    # '499.999' sin coma es miles (formato AR), no decimales
    if "," not in s and re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    return s


def _split_size(label: str, default: SizeSystem) -> tuple[str, SizeSystem]:
    raw = " ".join(label.split())
    m = SIZE_PREFIX_RE.match(raw)
    if m:
        return m.group(2).strip(), SizeSystem(m.group(1).upper())
    return raw, default


def _size_info(label: str, default: SizeSystem, target: BrandTarget | None, mens: bool) -> SizeInfo:
    """Match de etiqueta. Con equivalencia entre paréntesis ("43 (UK 10)") tienen que coincidir
    las dos con mi etiqueta; si una coincide y la otra no, es ambiguo: NULL + reporte."""
    m = SIZE_COMBINED_RE.match(" ".join(label.split()))
    value, system = _split_size(m.group(1) if m else label, default)
    if target is None:
        return SizeInfo(value, system, None)
    info = SizeNormalizer.label_match(value, system, target, mens=mens)
    if m is None or info.issue:
        return info
    other_system, other_value = m.group(2).upper(), m.group(3)
    mine = {parse_number(x) for x in target.labels_for(other_system)}
    if not mine:
        return info
    other_matches = parse_number(other_value) in mine
    if (info.size_us is not None) != other_matches:
        issue = f"{label!r}: {system.value} y {other_system} no coinciden con tu etiqueta a la vez"
        return SizeInfo(value, system, None, issue)
    return info


def suggest_model(tracked: TrackedConfig, title: str) -> tuple[str | None, str | None]:
    """(modelo trackeado que cubre el título, o variante nueva excluida por `exclude_terms`)."""
    model = covering_model(tracked, title, brand="adidas")
    if model is not None:
        return model.name, None
    return None, excluded_variant(tracked, title, brand="adidas")


def _listing(
    tracked: TrackedConfig,
    code: str,
    url: str,
    title: str,
    color: str | None,
    suggest: tuple[str | None, str | None],
) -> Listing:
    """Clasificación solo por código: mapeado, o sin asignar con el modelo (o variante) sugerido."""
    model = tracked.model_by_code().get(code)
    if model is not None:
        return Listing(
            STORE,
            code,
            url,
            title,
            code,
            "adidas",
            model.name,
            ListingStatus.MAPPED,
            color_name=color,
        )
    return Listing(
        STORE,
        code,
        url,
        title,
        code,
        "adidas",
        None,
        ListingStatus.UNMAPPED,
        suggest[0],
        color_name=color,
        suggested_new_model=suggest[1],
    )


def _other_colors(
    colors: list[EmbeddedColor],
    *,
    code: str,
    url: str,
    title: str,
    suggest: tuple[str | None, str | None],
    tracked: TrackedConfig,
    size_system: SizeSystem,
    ts: datetime,
    raw_ref: str | None,
    issues: list[str],
) -> list[ColorResult]:
    out: list[ColorResult] = []
    seen = {code}
    for c in colors:
        if c.code in seen:
            continue
        seen.add(c.code)
        sale = _first_price(c.sale_price, c.list_price)
        if sale is None:
            issues.append(f"{c.code}: otro color sin precio en la página; no se guarda")
            continue
        listed = _first_price(c.list_price) or sale
        if listed < sale:
            issues.append(f"{c.code}: lista {listed} menor que venta {sale}; se usa venta")
            listed = sale
        other_url = url.removesuffix(f"{code}.html") + f"{c.code}.html"
        snap = PriceSnapshot(
            store=STORE,
            store_product_id=c.code,
            ts=ts,
            size=SizeInfo(NO_SIZES, size_system, None),
            list_price=listed,
            sale_price=sale,
            currency="ARS",
            in_stock=True,  # está publicado; el stock por talle solo se ve en su propia página
            stock_qty=None,
            seller_id=None,
            raw_ref=raw_ref,
        )
        out.append(ColorResult(_listing(tracked, c.code, other_url, title, c.color, suggest), snap))
    return out


def check_not_blocked(texts: list[str | None]) -> None:
    low = " ".join(x for x in texts if x).lower()
    for marker in BLOCK_MARKERS:
        if marker in low:
            raise CaptureRejected(f"página de bloqueo (marcador {marker!r})")


def parse_capture(
    payload: CapturePayload,
    *,
    tracked: TrackedConfig,
    normalizer: SizeNormalizer,
    size_system: SizeSystem,
    ts: datetime,
    raw_ref: str | None = None,
) -> CaptureResult:
    product = payload.jsonld[0] if payload.jsonld else None
    emb = payload.embedded
    check_not_blocked([payload.title, product.name if product else None, emb.name if emb else None])

    # ---- código: URL = campo = JSON-LD = embebido (los que estén)
    code = url_code(payload.url)
    if code is None:
        raise CaptureRejected("la URL no es una página de producto de adidas.com.ar")
    candidates = {
        "campo": payload.style_code,
        "sku": product.sku if product else None,
        "productID": product.productID if product else None,
        "embebido": emb.code if emb else None,
    }
    for where, raw in candidates.items():
        if raw is None:
            continue
        norm = normalize_code(raw, "adidas")
        if norm != code:
            raise CaptureRejected(f"código de la URL {code} distinto del {where} ({raw!r})")

    # ---- precios
    offers = product.offer_list() if product else []
    sale = _first_price(
        *(o.price for o in offers),
        *(o.lowPrice for o in offers),
        emb.sale_price if emb else None,
        payload.dom.sale_text,
    )
    if sale is None:
        raise CaptureRejected("sin precio de venta")
    currencies = {c for c in [*(o.priceCurrency for o in offers), emb and emb.currency] if c}
    if currencies - {"ARS"}:
        raise CaptureRejected(f"moneda inesperada: {sorted(currencies)}")
    issues: list[str] = []
    listed = _first_price(emb.list_price if emb else None, payload.dom.list_text)
    if listed is None:
        listed = sale
    elif listed < sale:
        issues.append(
            f"{code}: precio de lista {listed} menor que el de venta {sale}; se usa venta"
        )
        listed = sale

    # ---- talles
    mens = not (emb and emb.gender and norm_text(emb.gender) in NOT_MENS)
    target = normalizer.label_targets.get("adidas")
    product_available = any("instock" in (o.availability or "").lower() for o in offers)
    # El DOM trae la disponibilidad por talle; el blob embebido solo la lista (respaldo).
    sizes: list[tuple[str, bool]]
    if payload.dom.sizes:
        sizes = [(s.label, not s.disabled) for s in payload.dom.sizes]
    elif emb and emb.sizes:
        sizes = [
            (s.label, s.available if s.available is not None else product_available)
            for s in emb.sizes
        ]
    else:
        sizes = []
    snaps: list[PriceSnapshot] = []
    mine: list[bool] = []

    def snap(info: SizeInfo, in_stock: bool) -> PriceSnapshot:
        return PriceSnapshot(
            store=STORE,
            store_product_id=code,
            ts=ts,
            size=info,
            list_price=listed,
            sale_price=sale,
            currency="ARS",
            in_stock=in_stock,
            stock_qty=None,
            seller_id=None,
            raw_ref=raw_ref,
        )

    seen: set[str] = set()
    for label, in_stock in sizes:
        info = _size_info(label, size_system, target, mens)
        if not info.size_raw or info.size_raw in seen:
            continue
        seen.add(info.size_raw)
        if info.issue:
            issues.append(f"{code}: {info.issue}")
        if info.size_us is not None:
            mine.append(in_stock)
        snaps.append(snap(SizeInfo(info.size_raw, info.size_system, info.size_us), in_stock))
    if not snaps:
        snaps.append(snap(SizeInfo(NO_SIZES, size_system, None), product_available or not offers))
        my_size = MY_SIZE_NOT_VISIBLE
    elif not mine:
        my_size = MY_SIZE_ABSENT
    else:
        my_size = MY_SIZE_IN_STOCK if any(mine) else MY_SIZE_OUT

    # ---- listing (solo por código) y otros colores del modelo
    title = (product.name if product else None) or (emb.name if emb else None) or payload.title
    title = title or code
    color = (emb.color if emb else None) or (product.color if product else None)
    listing = _listing(tracked, code, payload.url, title, color, suggest_model(tracked, title))
    colors = _other_colors(
        emb.colors if emb else [],
        code=code,
        url=payload.url,
        title=title,
        # el modelo del color capturado: así `map-code` sugiere el correcto para los otros
        suggest=(listing.model_name or listing.suggested_model, listing.suggested_new_model),
        tracked=tracked,
        size_system=size_system,
        ts=ts,
        raw_ref=raw_ref,
        issues=issues,
    )
    g = norm_text(emb.gender) if emb and emb.gender else ""
    gender = "women" if g in WOMENS else "men" if g in MENS_OR_UNISEX else None
    return CaptureResult(listing, snaps, sale, listed, my_size, issues, colors, gender)
