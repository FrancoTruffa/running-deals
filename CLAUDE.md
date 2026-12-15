# running-deals

Detector de ofertas reales de zapatillas de running en tiendas argentinas. La especificación completa está en `prompt-claude-code-running-deals.md`. Se trabaja **por fases**: al terminar cada una se corren los tests, se resume y se frena para revisión.

## Estado
- Fase 0 (discovery): hecha el 2026-12-15. El informe está en `docs/discovery.md`.

## Comunicación
- Respuestas, preguntas, docs y comentarios en **español**. Identificadores de código en inglés.

## Comandos
- `uv run pytest`: tests, siempre sin red y contra `tests/fixtures/`.
- `uv run ruff check .` y `uv run ruff format .`
- `uv run python scripts/discovery.py --store X --term "..." [--fetch PATH] [--visit PATH] [--skip-search]`: script descartable de la Fase 0. Abre Chrome visible y guarda en `discovery-out/` (ignorado por git).

## Reglas de scraping (no negociables)
- 1 request cada pocos segundos por dominio, con jitter. Nunca en paralelo al mismo dominio.
- Respetar robots.txt (ver `docs/discovery.md`). En Dabra está **prohibido `/on/demandware.store`**. En adidas, `/search?*` y `/api/products/*/availability`.
- No resolver CAPTCHAs, no usar servicios anti-bot, no rotar proxies. Un bloqueo se registra como `blocked` y se sigue con otra tienda.
- Detectar bloqueos **por contenido y no solo por status**: Akamai devuelve 200 con la página de error.
- Preferir JSON (API pública, JSON-LD) antes que el DOM.

## Decisiones tomadas
- Playwright usa el **Chrome local** (`channel="chrome"`) en modo **visible**, con un perfil temporal limpio.
- Nike = VTEX detrás de Cloudflare: Playwright + `fetch()` a `/api/catalog_system/...` desde la página. Newsport = VTEX sin protección: httpx directo. Es la misma lógica de parsing con distinto transporte.
- adidas.com.ar = `blocked` (Akamai, incluso con navegador real). No se intenta saltar.
- Dexter/Moov/Stockcenter = SFCC: parsing del HTML de `/buscar?q=` y de la PDP (JSON-LD + `li.variation-attribute-size`).
- Precios en **centavos enteros** (VTEX manda floats en pesos: convertir con `Decimal`). Timestamps en UTC en la base y mostrados en `America/Argentina/Cordoba`.
- Matching solo por código de artículo normalizado (Nike `AA0000-000`, adidas `AA0000`). Sin matching difuso. Dabra antepone un prefijo de marca (`AD`, `NI`) que hay que quitar. Newsport manda Nike sin guion.
- Talles normalizados a US con la información que da cada tienda (Nike: US directo; Newsport: sufijo del RefId/10; Dabra: tooltip). Si no hay certeza, `size_us = NULL`.
- El precio puede variar **por talle**.
