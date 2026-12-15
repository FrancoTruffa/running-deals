"""Parser VTEX compartido (Newsport, Nike) y su collector.

Fuente: /api/catalog_system/pub/products/search (ver docs/discovery.md). Un producto VTEX es un
color/código; sus `items` son los talles (SKU), cada uno con uno o más sellers.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlparse

from running_deals.codes import normalize_code
from running_deals.collectors.base import CollectorError, RawSink
from running_deals.config import StoreConfig, TrackedConfig, TrackedModel, VtexOptions
from running_deals.domain import CollectorReport, Listing, ListingStatus, PriceSnapshot
from running_deals.http.transport import BaseTransport
from running_deals.money import to_cents
from running_deals.sizing import SizeNormalizer

PAGE_SIZE = 50
MEN_GENDERS = {"hombre", "unisex"}
OFFER_PROMO_KEYS = ("Teasers", "PromotionTeasers", "DiscountHighLight", "GiftSkuIds", "BuyTogether")


# ---------------- parsing puro (testeable contra fixtures) ----------------


@dataclass
class ParsedProduct:
    product_id: str
    style_code: str | None
    raw_code: str | None
    title: str
    brand: str | None
    url: str
    genders: list[str]
    snapshots: list[PriceSnapshot] = field(default_factory=list)
    seller_conflicts: list[str] = field(default_factory=list)
    skipped_items: list[str] = field(default_factory=list)
    size_issues: list[str] = field(default_factory=list)


def _norm_text(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return " ".join(s.lower().split())


def _brand(raw: str | None) -> str | None:
    b = _norm_text(raw or "")
    if "nike" in b:
        return "nike"
    if "adidas" in b:
        return "adidas"
    return b or None


def pick_seller(sellers: list[dict[str, Any]]) -> dict[str, Any] | None:
    """sellerDefault=true; si no hay, el primero con IsAvailable; si no, el primero."""
    if not sellers:
        return None
    for s in sellers:
        if s.get("sellerDefault") is True:
            return s
    for s in sellers:
        if s.get("commertialOffer", {}).get("IsAvailable"):
            return s
    return sellers[0]


def seller_conflict(sellers: list[dict[str, Any]]) -> list[tuple[str, float]] | None:
    """Sellers con stock y precios distintos (solo se reporta, no se decide nada)."""
    with_stock = [
        (str(s.get("sellerId")), float(s["commertialOffer"]["Price"]))
        for s in sellers
        if s.get("commertialOffer", {}).get("AvailableQuantity", 0) > 0
    ]
    if len({p for _, p in with_stock}) > 1:
        return with_stock
    return None


def promo_tags(product: dict[str, Any], offer: dict[str, Any]) -> dict[str, Any]:
    """Campos de promoción no vacíos, tal cual vienen. No se calcula ningún precio con esto."""
    tags: dict[str, Any] = {k: offer[k] for k in OFFER_PROMO_KEYS if offer.get(k)}
    if offer.get("RewardValue"):
        tags["RewardValue"] = offer["RewardValue"]
    if product.get("clusterHighlights"):
        tags["clusterHighlights"] = product["clusterHighlights"]
    return tags


def _size_label(item: dict[str, Any], size_field: str) -> str:
    value = item.get(size_field)
    if isinstance(value, list) and value:
        return str(value[0])
    if isinstance(value, str) and value:
        return value
    return str(item.get("name", ""))


def _ref_id(item: dict[str, Any]) -> str | None:
    for ref in item.get("referenceId") or []:
        if ref.get("Key") == "RefId":
            return str(ref.get("Value"))
    return None


def parse_product(
    product: dict[str, Any],
    *,
    store: str,
    opts: VtexOptions,
    sizes: SizeNormalizer,
    ts: datetime,
    raw_ref: str | None,
) -> ParsedProduct:
    try:
        raw_code = product.get("productReference") or product.get("productReferenceCode")
        brand = _brand(product.get("brand"))
        genders = [_norm_text(g) for g in product.get("Género") or product.get("Genero") or []]
        parsed = ParsedProduct(
            product_id=str(product["productId"]),
            style_code=normalize_code(raw_code, brand),
            raw_code=raw_code,
            title=str(product["productName"]).strip(),
            brand=brand,
            url=str(product["link"]),
            genders=genders,
        )
        mens = bool(set(genders) & MEN_GENDERS)  # sin dato de género -> no se asume hombre
        for item in product["items"]:
            label = _size_label(item, opts.size_field)
            seller = pick_seller(item.get("sellers") or [])
            if seller is None:
                parsed.skipped_items.append(f"{label}: sin sellers")
                continue
            offer = seller["commertialOffer"]
            if not offer.get("Price"):
                parsed.skipped_items.append(f"{label}: precio 0")
                continue
            conflict = seller_conflict(item.get("sellers") or [])
            if conflict:
                parsed.seller_conflicts.append(
                    f"{store} {parsed.style_code or raw_code} talle {label}: {conflict}"
                )
            qty = int(offer.get("AvailableQuantity") or 0)
            size = sizes.vtex(opts, brand=brand, label=label, ref_id=_ref_id(item), mens=mens)
            if size.issue:
                parsed.size_issues.append(f"{store} {parsed.style_code or raw_code}: {size.issue}")
            parsed.snapshots.append(
                PriceSnapshot(
                    store=store,
                    store_product_id=parsed.product_id,
                    ts=ts,
                    size=size,
                    list_price=to_cents(offer.get("ListPrice") or offer["Price"]),
                    sale_price=to_cents(offer["Price"]),
                    currency="ARS",
                    in_stock=qty > 0 and bool(offer.get("IsAvailable", True)),
                    stock_qty=qty,  # VTEX lo topea (suele verse 10): indicador, no stock real
                    seller_id=str(seller.get("sellerId")) if seller.get("sellerId") else None,
                    promo_tags=promo_tags(product, offer),
                    raw_ref=raw_ref,
                )
            )
        return parsed
    except (KeyError, TypeError, ValueError) as e:
        raise CollectorError(f"producto VTEX con estructura inesperada: {e!r}") from e


# ---------------- clasificación (mapped / unmapped / descartado) ----------------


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

    title = _norm_text(parsed.title)
    who = f"{parsed.style_code or parsed.raw_code} «{parsed.title}»"
    if parsed.genders and not (set(parsed.genders) & MEN_GENDERS):
        return None, f"{who}: no es de hombre ({', '.join(parsed.genders)})"
    if parsed.brand and parsed.brand != search_model.brand:
        return None, f"{who}: otra marca ({parsed.brand})"
    if not all(w in title for w in _norm_text(search_term).split()):
        return None, f"{who}: el título no contiene «{search_term}»"
    for term in search_model.exclude_terms:
        if _norm_text(term) in title:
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
    )


# ---------------- collector ----------------


class VtexCollector:
    """discover() hace una búsqueda `ft=` por término y cachea; snapshot() usa esa caché."""

    def __init__(
        self,
        store: str,
        cfg: StoreConfig,
        transport: BaseTransport,
        sizes: SizeNormalizer,
        tracked: TrackedConfig,
        raw_sink: RawSink,
        *,
        max_pages: int = 3,
        now: Any = None,
    ) -> None:
        if cfg.vtex is None:
            raise ValueError(f"{store}: falta la sección vtex en stores.yaml")
        self.store = store
        self.opts = cfg.vtex
        self.transport = transport
        self.sizes = sizes
        self.tracked = tracked
        self.raw_sink = raw_sink
        self.max_pages = max_pages
        self._now = now or (lambda: datetime.now(UTC))
        self.report = CollectorReport()
        self._cache: dict[str, tuple[dict[str, Any], str]] = {}

    async def _search(self, term: str) -> list[tuple[dict[str, Any], str]]:
        out: list[tuple[dict[str, Any], str]] = []
        for page in range(self.max_pages):
            a, b = page * PAGE_SIZE, (page + 1) * PAGE_SIZE - 1
            path = f"/api/catalog_system/pub/products/search?ft={quote(term)}&_from={a}&_to={b}"
            res = await self.transport.get_json(path)
            ref = self.raw_sink(f"search_{term}_p{page}", res.text)
            if not isinstance(res.data, list):
                raise CollectorError(f"búsqueda VTEX: se esperaba una lista en {path}")
            out.extend((p, ref) for p in res.data)
            if len(res.data) < PAGE_SIZE:
                break
        return out

    async def discover(self, model: TrackedModel) -> list[Listing]:
        listings: dict[str, Listing] = {}
        ts = self._now()
        for term in model.search_terms:
            for product, ref in await self._search(term):
                parsed = parse_product(
                    product, store=self.store, opts=self.opts, sizes=self.sizes, ts=ts, raw_ref=ref
                )
                listing, why = classify(
                    parsed,
                    store=self.store,
                    tracked=self.tracked,
                    search_model=model,
                    search_term=term,
                )
                if listing is None:
                    self.report.skipped.append(f"{self.store}: {why}")
                    continue
                self._cache[parsed.product_id] = (product, ref)
                if listing.status is ListingStatus.UNMAPPED and parsed.product_id not in listings:
                    self.report.unmapped.append(listing)
                listings[parsed.product_id] = listing
        return list(listings.values())

    async def snapshot(self, listing: Listing) -> list[PriceSnapshot]:
        cached = self._cache.get(listing.store_product_id)
        if cached is None:
            cached = await self._fetch_product(listing)
            if cached is None:
                self.report.notes.append(
                    f"{self.store}: {listing.style_code} ya no aparece ({listing.url})"
                )
                return []
        product, ref = cached
        parsed = parse_product(
            product, store=self.store, opts=self.opts, sizes=self.sizes, ts=self._now(), raw_ref=ref
        )
        self.report.seller_conflicts.extend(parsed.seller_conflicts)
        for issue in parsed.size_issues:
            self.report.add_size_issue(issue)
        return parsed.snapshots

    async def _fetch_product(self, listing: Listing) -> tuple[dict[str, Any], str] | None:
        """Fallback para listings conocidos que no salieron en la búsqueda de esta corrida."""
        link_text = urlparse(listing.url).path.strip("/").removesuffix("/p")
        res = await self.transport.get_json(
            f"/api/catalog_system/pub/products/search/{link_text}/p"
        )
        ref = self.raw_sink(f"product_{link_text}", res.text)
        if not isinstance(res.data, list) or not res.data:
            return None
        product: dict[str, Any] = res.data[0]
        self._cache[listing.store_product_id] = (product, ref)
        return product, ref
