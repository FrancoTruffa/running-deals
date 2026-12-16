"""Collector SFCC del grupo Dabra (dexter, moov, stockcenter): solo HTML permitido.

- Búsqueda: `/buscar?q=` (y `&start=N&sz=M` para paginar). Nunca `/on/demandware.store`.
- PDP: `/{slug}/{PID}.html`, con JSON-LD `Product`, precios en `.product-detail .prices`,
  talles en `li.variation-attribute-size` (AR en `data-attr-value`, tooltip US/UK/EU/CM) y
  género en la ficha.
- Sin resultados: la tienda muestra un marcador ("No encontramos resultados…") y a veces tiles de
  relleno, que se descartan.

Ver docs/discovery.md (Fase 0 y Fase 2).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlparse

from selectolax.lexbor import LexborHTMLParser, LexborNode

from running_deals.codes import dabra_code
from running_deals.collectors.base import CollectorError, RawSink
from running_deals.collectors.common import ParsedProduct, classify, norm_text
from running_deals.config import SfccOptions, StoreConfig, TrackedConfig, TrackedModel
from running_deals.domain import CollectorReport, Listing, ListingStatus, PriceSnapshot
from running_deals.http.transport import BaseTransport
from running_deals.money import to_cents
from running_deals.sizing import SizeNormalizer

_TOOLTIP_RE = re.compile(r"^\s*([A-Z]{2})\s*:\s*(.+?)\s*$")
_COUNT_RE = re.compile(r"(\d[\d.]*)\s+resultados", re.IGNORECASE)


# ---------------- parsing puro (testeable contra fixtures) ----------------


@dataclass(frozen=True)
class SearchTile:
    pid: str
    brand: str | None
    style_code: str | None
    title: str
    path: str  # path de la PDP, relativo al dominio
    sale_price: int | None
    list_price: int | None


@dataclass
class SearchPage:
    no_results: bool
    total: int | None
    tiles: list[SearchTile] = field(default_factory=list)
    filler_discarded: int = 0  # tiles de relleno descartados por el marcador de "sin resultados"


def _attr(node: LexborNode | None, name: str) -> str | None:
    if node is None:
        return None
    value = node.attributes.get(name)
    return value if value else None


def _text(node: LexborNode | None) -> str:
    return " ".join(node.text().split()) if node is not None else ""


def _cents(raw: str | None) -> int | None:
    return to_cents(raw) if raw else None


def _prices(scope: LexborNode) -> tuple[int | None, int | None]:
    """(venta, lista) dentro de un bloque `.prices`. El tachado está dentro de `.sales`."""
    sale = _cents(_attr(scope.css_first(".sales > .value"), "content"))
    strike = _cents(_attr(scope.css_first(".strike-through.list .value"), "content"))
    return sale, strike


def parse_search(html: str, opts: SfccOptions) -> SearchPage:
    tree = LexborHTMLParser(html)
    tiles_nodes = tree.css(".product[data-pid]")
    if opts.no_results_marker in html:
        return SearchPage(no_results=True, total=0, filler_discarded=len(tiles_nodes))
    count_node = tree.css_first(".search-result-count")
    if count_node is None:
        raise CollectorError("búsqueda SFCC sin marcador de 'sin resultados' ni contador")
    m = _COUNT_RE.search(_text(count_node))
    total = int(m.group(1).replace(".", "")) if m else None
    page = SearchPage(no_results=False, total=total)
    seen: set[str] = set()
    for node in tiles_nodes:
        pid = (node.attributes.get("data-pid") or "").strip()
        if not pid or pid in seen:
            continue
        seen.add(pid)
        link = node.css_first(".pdp-link a")
        href = _attr(link, "href")
        if href is None:
            raise CollectorError(f"tile {pid} sin link a la PDP")
        brand, code = dabra_code(pid)
        sale, strike = _prices(node)
        page.tiles.append(
            SearchTile(
                pid=pid,
                brand=brand,
                style_code=code,
                title=_text(link),
                path=urlparse(href).path,
                sale_price=sale,
                list_price=strike or sale,
            )
        )
    if total and not page.tiles:
        raise CollectorError(f"búsqueda SFCC: dice {total} resultados pero no hay tiles")
    return page


def _json_ld_product(tree: LexborHTMLParser) -> dict[str, Any] | None:
    for node in tree.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.text())
        except json.JSONDecodeError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and item.get("@type") == "Product":
                return item
    return None


def _color(detail: LexborNode) -> str | None:
    """Ficha de la PDP: `<span class="label">Color:</span> Naranja`."""
    for label in detail.css("span.label"):
        if norm_text(label.text()).startswith("color"):
            parent = label.parent
            value = _text(parent).split(":", 1)[-1].strip() if parent is not None else ""
            return value or None
    return None


def _genders(detail: LexborNode) -> list[str]:
    for label in detail.css("span.label"):
        if norm_text(label.text()).startswith("genero"):
            parent = label.parent
            if parent is None:
                return []
            value = _text(parent).split(":", 1)[-1]
            return [norm_text(v) for v in value.split(",") if v.strip()]
    return []


def _tooltip(li: LexborNode) -> dict[str, str]:
    out: dict[str, str] = {}
    for div in li.css(".tooltip div"):
        m = _TOOLTIP_RE.match(_text(div))
        if m:
            out[m.group(1)] = m.group(2)
    return out


def is_product_page(html: str) -> bool:
    return LexborHTMLParser(html).css_first(".product-detail") is not None


def parse_product(
    html: str,
    *,
    store: str,
    url: str,
    opts: SfccOptions,
    sizes: SizeNormalizer,
    ts: datetime,
    raw_ref: str | None,
) -> ParsedProduct:
    tree = LexborHTMLParser(html)
    detail = tree.css_first(".product-detail")
    if detail is None:
        raise CollectorError(f"PDP sin .product-detail: {url}")
    ld = _json_ld_product(tree) or {}
    pid = str(ld.get("mpn") or ld.get("sku") or "") or _attr(detail, "data-pid") or ""
    if not pid:
        pid = urlparse(url).path.rsplit("/", 1)[-1].removesuffix(".html")
    brand, code = dabra_code(pid)
    title = str(ld.get("name") or "") or _text(tree.css_first("h1"))

    prices = detail.css_first(".prices")
    if prices is None:
        raise CollectorError(f"PDP sin bloque de precios: {url}")
    sale, strike = _prices(prices)
    if sale is None:
        offer = ld.get("offers") or {}
        sale = _cents(str(offer.get("price"))) if isinstance(offer, dict) else None
    if sale is None:
        raise CollectorError(f"PDP sin precio: {url}")
    list_price = strike or sale

    genders = _genders(detail)
    mens = not genders or bool(set(genders) & {"hombre", "unisex"})
    parsed = ParsedProduct(
        product_id=pid,
        style_code=code,
        raw_code=pid,
        title=title,
        brand=brand,
        url=url,
        genders=genders,
        color_name=_color(detail),
    )
    lis = detail.css("li.variation-attribute-size")
    if not lis:
        raise CollectorError(f"PDP sin talles: {url}")
    for li in lis:
        label = (li.attributes.get("data-attr-value") or "").strip()
        if not label:
            parsed.skipped_items.append("talle sin data-attr-value")
            continue
        size = sizes.sfcc(
            brand=brand, label=label, tooltip=_tooltip(li), mens=mens, system=opts.size_system
        )
        if size.issue:
            parsed.size_issues.append(f"{store} {code or pid}: {size.issue}")
        in_stock = "disabled" not in (li.attributes.get("class") or "").split()
        parsed.snapshots.append(
            PriceSnapshot(
                store=store,
                store_product_id=pid,
                ts=ts,
                size=size,
                list_price=list_price,
                sale_price=sale,
                currency="ARS",
                in_stock=in_stock,
                stock_qty=None,  # Dabra no informa cantidad
                seller_id=None,
                promo_tags={},
                raw_ref=raw_ref,
            )
        )
    return parsed


# ---------------- collector ----------------


def _tile_as_product(tile: SearchTile, base_url: str) -> ParsedProduct:
    return ParsedProduct(
        product_id=tile.pid,
        style_code=tile.style_code,
        raw_code=tile.pid,
        title=tile.title,
        brand=tile.brand,
        url=base_url + tile.path,
        genders=[],
    )


class SfccCollector:
    """discover(): una búsqueda por término, filtro por tile y una PDP por candidato (cacheada).
    snapshot(): usa la PDP cacheada o, para listings conocidos, la pide por su URL."""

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
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if cfg.sfcc is None:
            raise ValueError(f"{store}: falta la sección sfcc en stores.yaml")
        self.store = store
        self.opts = cfg.sfcc
        self.base_url = cfg.base_url.rstrip("/")
        self.transport = transport
        self.sizes = sizes
        self.tracked = tracked
        self.raw_sink = raw_sink
        self.max_pages = max_pages
        self._now = now or (lambda: datetime.now(UTC))
        self.report = CollectorReport()
        self._pdp: dict[str, tuple[str, str, str]] = {}  # pid -> (html, raw_ref, url)
        self._searches: dict[str, list[SearchTile]] = {}
        self._missing: set[str] = set()  # PDPs que no existen (404 o sin .product-detail)

    async def _search(self, term: str) -> list[SearchTile]:
        if term in self._searches:
            return self._searches[term]
        tiles: list[SearchTile] = []
        base = f"{self.opts.search_path}?q={quote(term)}"
        path = base
        for page_no in range(self.max_pages):
            res = await self.transport.get_text(path)
            self.raw_sink(f"search_{term}_p{page_no}", res.text)
            page = parse_search(res.text, self.opts)
            if page.no_results:
                if page.filler_discarded:
                    self.report.skipped.append(
                        f"{self.store}: «{term}» sin resultados; "
                        f"{page.filler_discarded} tiles de relleno descartados"
                    )
                break
            new = [t for t in page.tiles if t.pid not in {x.pid for x in tiles}]
            tiles.extend(new)
            if not page.total or len(tiles) >= page.total or not new:
                break
            if page_no + 1 == self.max_pages:
                self.report.notes.append(
                    f"{self.store}: «{term}» tiene {page.total} resultados; "
                    f"se leyeron {len(tiles)} (max_pages={self.max_pages})"
                )
                break
            path = f"{base}&start={len(tiles)}&sz={len(page.tiles)}"
        self._searches[term] = tiles
        return tiles

    async def _get_pdp(self, pid: str, path: str) -> tuple[str, str, str] | None:
        if pid in self._pdp:
            return self._pdp[pid]
        if pid in self._missing:
            return None
        res = await self.transport.get_text(path, allow_404=True)
        if res.status == 404 or not is_product_page(res.text):
            self._missing.add(pid)
            self.report.notes.append(f"{self.store}: {pid} sin PDP ({path})")
            return None
        ref = self.raw_sink(f"product_{pid}", res.text)
        entry = (res.text, ref, self.base_url + path)
        self._pdp[pid] = entry
        return entry

    def _parse(self, entry: tuple[str, str, str]) -> ParsedProduct:
        html, ref, url = entry
        return parse_product(
            html,
            store=self.store,
            url=url,
            opts=self.opts,
            sizes=self.sizes,
            ts=self._now(),
            raw_ref=ref,
        )

    async def discover(self, model: TrackedModel) -> list[Listing]:
        listings: dict[str, Listing] = {}
        mapped_codes = self.tracked.model_by_code()
        for term in model.search_terms:
            for tile in await self._search(term):
                # 1) filtro barato por tile: evita pedir PDPs que no pueden ser del modelo
                if tile.style_code not in mapped_codes:
                    title = norm_text(tile.title)
                    if "mujer" in title.split() and not {"hombre", "unisex"} & set(title.split()):
                        self.report.skipped.append(
                            f"{self.store}: {tile.style_code or tile.pid} «{tile.title}»: "
                            "no es de hombre (título)"
                        )
                        continue
                    pre, why = classify(
                        _tile_as_product(tile, self.base_url),
                        store=self.store,
                        tracked=self.tracked,
                        search_model=model,
                        search_term=term,
                    )
                    if pre is None:
                        self.report.skipped.append(f"{self.store}: {why}")
                        continue
                # 2) PDP: género, talles y precio (fuente de verdad)
                entry = await self._get_pdp(tile.pid, tile.path)
                if entry is None:
                    continue
                parsed = self._parse(entry)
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
                if listing.status is ListingStatus.UNMAPPED and parsed.product_id not in listings:
                    self.report.unmapped.append(listing)
                listings[parsed.product_id] = listing
        return list(listings.values())

    async def snapshot(self, listing: Listing) -> list[PriceSnapshot]:
        entry = self._pdp.get(listing.store_product_id)
        if entry is None:
            entry = await self._get_pdp(listing.store_product_id, urlparse(listing.url).path)
            if entry is None:
                self.report.notes.append(
                    f"{self.store}: {listing.style_code} ya no aparece ({listing.url})"
                )
                return []
        parsed = self._parse(entry)
        for issue in parsed.size_issues:
            self.report.add_size_issue(issue)
        return parsed.snapshots
