"""Recorta una página de producto de adidas.com.ar guardada a mano y la deja como fixture.

    uv run python scripts/trim_adidas_fixture.py <página.html> <nombre>
    -> tests/fixtures/adidas_manual/<nombre>.html.gz

La página sale de `copy(document.documentElement.outerHTML)` en tu Chrome (DOM ya renderizado).
Del original queda solo lo que usa `userscripts/src/extract.js`, más los "anzuelos" que el
script tiene que ignorar:
- <title> y los JSON-LD (sin `review`, `image` ni `videos`: nombres de terceros y peso);
- `__NEXT_DATA__` reducido a la query `/api/products/<código>` (sin el resto del blob);
- `__ECOM_BAG__` / `__ECOM_WISHLIST__` (carrito y wishlist; tienen que quedar fuera del payload);
- el bloque de precio del producto, el selector de talles y la primera tarjeta de recomendados
  (otro `main-price` que el script NO tiene que tomar).
Después pasa por `scripts/scrub_fixtures.py`. Falla si queda algo con forma de email o de token.
"""

from __future__ import annotations

import gzip
import html as html_lib
import json
import re
import sys
from pathlib import Path
from typing import Any

from selectolax.lexbor import LexborHTMLParser, LexborNode

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "tests" / "fixtures" / "adidas_manual"
DROP_LD_KEYS = {"review", "image", "videos", "aggregateRating", "description"}
KEEP_PRODUCT_KEYS = {
    "id",
    "name",
    "model_number",
    "product_type",
    "pricing_information",
    "price_information",
    "variation_list",
    "product_link_list",  # otros colores del modelo (Fase 3: colores)
}
DROP_LINK_KEYS = {"image", "altImage", "source", "team_kits"}
KEEP_ATTRIBUTES = {"gender", "category", "color", "productType", "sport", "sale", "outlet"}
SUSPICIOUS = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
    r"|csrf|dwsid|sessionid|access_?token|refresh_?token|Bearer ",
    re.IGNORECASE,
)


def _product_query(next_data: dict[str, Any]) -> dict[str, Any]:
    queries = next_data["props"]["pageProps"]["dehydratedState"]["queries"]
    for q in queries:
        key = q.get("queryKey") or []
        if key and str(key[0]).startswith("/api/products/"):
            data = q["state"]["data"]
            slim = {k: v for k, v in data.items() if k in KEEP_PRODUCT_KEYS}
            attrs = data.get("attribute_list") or {}
            slim["attribute_list"] = {k: v for k, v in attrs.items() if k in KEEP_ATTRIBUTES}
            if "product_link_list" in slim:
                slim["product_link_list"] = [
                    {k: v for k, v in link.items() if k not in DROP_LINK_KEYS}
                    for link in slim["product_link_list"]
                ]
            return {"queryKey": key, "state": {"data": slim}}
    raise SystemExit("no encontré la query /api/products/<código> en __NEXT_DATA__")


def _outer(node: LexborNode | None) -> str:
    return node.html or "" if node is not None else ""


def trim(html: str) -> str:
    t = LexborHTMLParser(html)
    title = t.css_first("title")
    parts = [
        "<!DOCTYPE html>",
        "<!-- Recortado de una página real de adidas.com.ar (DOM renderizado, sin sesión) con",
        "     scripts/trim_adidas_fixture.py. Solo lo que usa userscripts/src/extract.js. -->",
        '<html lang="es-AR"><head>',
        f"<title>{title.text() if title else ''}</title>",
    ]
    for s in t.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(s.text())
        except ValueError:
            continue
        if isinstance(data, dict):
            data = {k: v for k, v in data.items() if k not in DROP_LD_KEYS}
        parts.append(
            '<script type="application/ld+json">'
            + json.dumps(data, ensure_ascii=False)
            + "</script>"
        )
    nd = t.css_first("#__NEXT_DATA__")
    if nd is not None:
        slim = {
            "props": {
                "pageProps": {
                    "dehydratedState": {"queries": [_product_query(json.loads(nd.text()))]}
                }
            }
        }
        parts.append(
            '<script id="__NEXT_DATA__" type="application/json">'
            + json.dumps(slim, ensure_ascii=False)
            + "</script>"
        )
    for s in t.css("script"):
        if (s.attributes.get("id") or "").startswith("__ECOM_"):
            parts.append(_outer(s))
    parts.append("</head><body>")
    parts.append(_outer(t.css_first('[class*="product-description_product-price"]')))
    sizes = t.css_first('[class*="size-selector_sizes"]')
    parts.append(_outer(sizes))
    # selector de colores, solo los links (sin imágenes): marca el color actual con aria-current
    links = []
    for item in t.css('[data-testid="color-variation-link"]'):
        a = item.css_first("a")
        if a is None:
            continue
        href = html_lib.escape(a.attributes.get("href") or "")
        cur = html_lib.escape(a.attributes.get("aria-current") or "false")
        links.append(
            f'<div data-testid="color-variation-link"><a href="{href}" aria-current="{cur}"></a></div>'
        )
    if links:  # la página los repite (mobile y desktop)
        parts.append("<nav>" + "".join(dict.fromkeys(links)) + "</nav>")
    parts.append(_outer(t.css_first('section[data-testid="product-card-content"]')))
    parts.append("</body></html>\n")
    return "\n".join(parts)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    src, name = Path(argv[0]), argv[1]
    out = trim(src.read_text(encoding="utf-8"))
    sys.path.insert(0, str(ROOT))
    from scripts.scrub_fixtures import scrub_text

    out = scrub_text(out)
    bad = sorted({m.group(0)[:3] + "…" for m in SUSPICIOUS.finditer(out)})
    if bad:
        print(f"quedan cosas sospechosas en el recorte ({bad}): revisalo a mano antes de usarlo")
        return 1
    dst = OUT_DIR / f"{name}.html.gz"
    dst.write_bytes(gzip.compress(out.encode("utf-8"), mtime=0))
    print(f"{dst.relative_to(ROOT)}: {len(out) // 1024} KB sin comprimir")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
