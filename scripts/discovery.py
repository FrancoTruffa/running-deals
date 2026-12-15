"""Herramienta de discovery: captura XHR/fetch, JSON-LD y HTML al buscar y abrir productos.

No es un collector: sirve para volver a relevar una tienda cuando cambia el sitio.
Guía completa en docs/discovery-tool.md. Uso básico:
    uv run python scripts/discovery.py --store newsport --term "alphafly 3"

Reglas: navegación secuencial, jitter de 3-6 s entre acciones, sin paralelismo,
sin resolver challenges. Si se detecta bloqueo se registra y se corta esa tienda.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote_plus, urlparse

from playwright.async_api import Page, Response, async_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "discovery-out"

STORES: dict[str, dict[str, str]] = {
    "nike": {"base": "https://www.nike.com.ar", "search": "/{slug}?_q={q}&map=ft"},
    "adidas": {"base": "https://www.adidas.com.ar", "search": ""},  # robots.txt prohíbe /search?*
    "newsport": {"base": "https://www.newsport.com.ar", "search": "/{slug}?_q={q}&map=ft"},
    "dexter": {"base": "https://www.dexter.com.ar", "search": "/buscar?q={q}"},
    "moov": {"base": "https://www.moov.com.ar", "search": "/buscar?q={q}"},
    "stockcenter": {"base": "https://www.stockcenter.com.ar", "search": "/buscar?q={q}"},
}

BLOCK_MARKERS = [
    "attention required! | cloudflare",
    "just a moment...",
    "cf-chl",
    "unable to give you access to our site",
    "access denied",
    "reference error:",
    "px-captcha",
]

SKIP_EXT = re.compile(r"\.(png|jpe?g|gif|webp|svg|woff2?|ttf|css|ico|mp4)(\?|$)", re.I)


async def jitter() -> None:
    await asyncio.sleep(random.uniform(3.0, 6.0))


def safe_name(url: str, idx: int) -> str:
    p = urlparse(url)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", (p.netloc + p.path))[:120]
    return f"{idx:03d}_{stem}"


class Capture:
    def __init__(self, outdir: Path) -> None:
        self.outdir = outdir
        self.idx = 0
        self.index: list[dict[str, object]] = []
        self.pending: set[asyncio.Task[None]] = set()

    def on_response(self, resp: Response) -> None:
        task = asyncio.create_task(self._save(resp))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def _save(self, resp: Response) -> None:
        req = resp.request
        url = resp.url
        if SKIP_EXT.search(url):
            return
        ctype = (resp.headers.get("content-type") or "").lower()
        is_xhr = req.resource_type in ("xhr", "fetch")
        if not (is_xhr or "json" in ctype):
            return
        try:
            body = await asyncio.wait_for(resp.body(), timeout=15)
        except Exception:  # noqa: BLE001 - sin body, streaming o timeout
            return
        self.idx += 1
        name = safe_name(url, self.idx)
        ext = ".json" if "json" in ctype else ".txt"
        (self.outdir / "xhr").mkdir(parents=True, exist_ok=True)
        (self.outdir / "xhr" / f"{name}{ext}").write_bytes(body)
        self.index.append(
            {
                "file": f"xhr/{name}{ext}",
                "url": url,
                "method": req.method,
                "post_data": req.post_data,
                "status": resp.status,
                "content_type": ctype,
                "resource_type": req.resource_type,
                "bytes": len(body),
            }
        )

    async def flush(self) -> None:
        if self.pending:
            await asyncio.wait(self.pending, timeout=20)
        (self.outdir / "index.json").write_text(
            json.dumps(self.index, indent=2, ensure_ascii=False)
        )


async def snapshot_page(page: Page, outdir: Path, label: str) -> dict[str, object]:
    html = await page.content()
    (outdir / f"{label}.html").write_text(html)
    ld = await page.eval_on_selector_all(
        'script[type="application/ld+json"]', "els => els.map(e => e.textContent)"
    )
    (outdir / f"{label}.jsonld.json").write_text(json.dumps(ld, indent=2, ensure_ascii=False))
    title = await page.title()
    low = html.lower()
    markers = [m for m in BLOCK_MARKERS if m in low or m in title.lower()]
    info = {
        "label": label,
        "url": page.url,
        "title": title,
        "html_bytes": len(html),
        "jsonld_count": len(ld),
        "block_markers": markers,
        "has_next_data": "__NEXT_DATA__" in html,
        "has_vtex_state": "__STATE__" in html or "vtex" in low,
        "has_sfcc": "demandware" in low,
    }
    return info


async def run(
    store: str,
    term: str,
    max_products: int,
    fetch_paths: list[str],
    skip_search: bool,
    visit_paths: list[str],
) -> None:
    cfg = STORES[store]
    base = cfg["base"]
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    outdir = OUT / store / f"{ts}_{term.replace(' ', '-')}"
    outdir.mkdir(parents=True, exist_ok=True)
    cap = Capture(outdir)
    report: dict[str, object] = {"store": store, "term": term, "pages": [], "blocked": False}
    pages: list[dict[str, object]] = report["pages"]  # type: ignore[assignment]

    async with async_playwright() as pw:
        profile = tempfile.mkdtemp(prefix="rd-profile-")
        ctx = await pw.chromium.launch_persistent_context(
            profile,
            channel="chrome",
            headless=False,
            locale="es-AR",
            timezone_id="America/Argentina/Cordoba",
            viewport={"width": 1366, "height": 900},
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        page.on("response", cap.on_response)

        async def visit(url: str, label: str) -> dict[str, object] | None:
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            except Exception as e:  # noqa: BLE001
                pages.append({"label": label, "url": url, "error": repr(e)})
                return None
            try:
                await page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception:  # noqa: BLE001
                pass
            await page.mouse.wheel(0, 2500)
            await asyncio.sleep(2)
            info = await snapshot_page(page, outdir, label)
            info["status"] = resp.status if resp else None
            pages.append(info)
            if (resp and resp.status in (403, 429)) or info["block_markers"]:
                report["blocked"] = True
            return info

        for i, vpath in enumerate(visit_paths):
            await visit(base + vpath, f"visit_{i}")
            await jitter()
        if visit_paths:
            skip_search = True

        if not visit_paths:
            await visit(base + "/robots.txt", "robots")
            robots_txt = await page.evaluate("document.body ? document.body.innerText : ''")
            (outdir / "robots.txt").write_text(robots_txt)
            await jitter()

        if not report["blocked"] and not visit_paths:
            await visit(base + "/", "home")
            await jitter()
        fetched: list[dict[str, object]] = []
        report["fetched"] = fetched
        for i, path in enumerate(fetch_paths):
            if report["blocked"]:
                break
            res = await page.evaluate(
                """async (u) => { const r = await fetch(u, {credentials: 'include'});
                    return {status: r.status, ctype: r.headers.get('content-type'), body: await r.text()}; }""",
                base + path,
            )
            name = f"fetch_{i:02d}.json" if "json" in (res["ctype"] or "") else f"fetch_{i:02d}.txt"
            (outdir / name).write_text(res["body"])
            fetched.append(
                {
                    "path": path,
                    "status": res["status"],
                    "ctype": res["ctype"],
                    "bytes": len(res["body"]),
                    "file": name,
                }
            )
            if res["status"] in (403, 429):
                report["blocked"] = True
            await jitter()
        if not report["blocked"] and not skip_search and cfg["search"]:
            slug = quote_plus(term).replace("+", "%20")
            url = base + cfg["search"].format(q=quote_plus(term), slug=slug)
            await visit(url, "search")
            # links de producto que contengan las palabras del término
            slug_term = "-".join(w.lower() for w in term.split())
            hrefs: list[str] = await page.eval_on_selector_all(
                "a[href]", "els => els.map(e => e.href)"
            )
            seen: list[str] = []
            for h in hrefs:
                hl = h.lower()
                if urlparse(h).netloc != urlparse(base).netloc:
                    continue
                if slug_term in hl and h.split("?")[0] not in seen:
                    seen.append(h.split("?")[0])
            report["product_links"] = seen
            for i, link in enumerate(seen[:max_products]):
                if report["blocked"]:
                    break
                await jitter()
                await visit(link, f"product_{i}")

        await asyncio.sleep(2)
        page.remove_listener("response", cap.on_response)
        await cap.flush()
        try:
            await asyncio.wait_for(ctx.close(), timeout=20)
        except Exception:  # noqa: BLE001
            pass

    report["xhr_count"] = len(cap.index)
    (outdir / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(json.dumps(report, indent=2, ensure_ascii=False))
    print(f"\nSalida: {outdir}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", required=True, choices=sorted(STORES))
    ap.add_argument("--term", required=True)
    ap.add_argument("--max-products", type=int, default=2)
    ap.add_argument(
        "--fetch", action="append", default=[], help="path a pedir con fetch() desde la página"
    )
    ap.add_argument("--skip-search", action="store_true")
    ap.add_argument("--visit", action="append", default=[], help="path a abrir directo")
    a = ap.parse_args()
    asyncio.run(run(a.store, a.term, a.max_products, a.fetch, a.skip_search, a.visit))


if __name__ == "__main__":
    main()
