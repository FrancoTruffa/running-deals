# running-deals

Detector de ofertas reales de zapatillas de running en tiendas argentinas, **en mi talle**. La especificación vigente es `docs/prompts/v2.md`; `docs/prompts/v1.md` es la original, solo como histórico.

## Forma de trabajo
- Se trabaja **por fases**. Cada fase empieza en plan mode, con el plan aprobado antes de escribir código. Al terminar: tests + ruff + mypy, resumen y **frenar para revisión**.
- Commits chicos, uno por bloque lógico, con mensajes descriptivos.
- Respuestas, preguntas, docs y comentarios en **español**. Identificadores de código en inglés.
- No inventar endpoints ni estructuras: si algo no coincide con la realidad, avisar y proponer alternativa.

## Estado
- Fase 0 (discovery): hecha el 2026-12-15 → `docs/discovery.md`.
- Fase 1 (esqueleto + VTEX Newsport/Nike + talles): hecha el 2026-12-15. Talles de Nike **confirmados**: US 10.5 y 11.
- Fase 2 (SFCC: Dexter, moov, stockcenter): hecha el 2026-12-15.
- Próxima: Fase 3 (captura asistida de adidas).

## Fases (v2)
1. Esqueleto + parser VTEX compartido + Newsport + Nike + módulo de talles. **Frenar para que confirme los talles de Nike.**
2. SFCC: Dexter, moov y stockcenter (antes, discovery corto de moov y stockcenter).
3. Captura asistida de adidas (userscript Tampermonkey + capture-server local).
4. Mercado Libre: API oficial, solo tiendas oficiales (adidas, Nike, Dexter).
5. Reglas + Telegram + antispam + promos bancarias + empujones.
6. Scheduler adaptativo, health, stats, Docker, README.

## Comandos
- `uv run pytest`: tests, siempre sin red y contra `tests/fixtures/`.
- `uv run ruff check .`, `uv run ruff format .` y `uv run mypy` (estricto sobre `src/`).
- CLI: `uv run running-deals init-db | discover | run-once [--store X] [--force] | history --model "..." [--size-us 10.5] | sizes | map-code CODE --model "..."`.
- Base: `data/running_deals.sqlite` (se puede cambiar con `RD_DB`). Bronze: `data/raw/{store}/{fecha}/`.
- `uv run python scripts/discovery.py ...`: herramienta para volver a hacer discovery cuando cambia un sitio. Ver `docs/discovery-tool.md`. **No se borra.**

## Reglas de scraping (no negociables)
- 1 request cada pocos segundos por dominio, con jitter. Nunca concurrencia contra el mismo dominio.
- Respetar robots.txt (ver `docs/discovery.md`): en Dabra está prohibido `/on/demandware.store`; en adidas, `/search?*` y `/api/products/*/availability`.
- No resolver CAPTCHAs, no usar servicios anti-bot, no rotar proxies, **no usar plugins stealth ni falsear fingerprint o user agent**.
- Detectar bloqueos **por contenido y no solo por status**: Akamai devuelve 200 con la página de error. Un bloqueo o desafío marca la corrida como `blocked` y se sigue con otra tienda.
- Corre desde la Mac de casa (IP residencial), no desde la nube.

## Decisiones por tienda
- **Newsport:** VTEX, httpx directo a `/api/catalog_system/pub/products/search`.
- **Nike (nike.com.ar):** VTEX detrás de Cloudflare. Playwright con Chrome normal abre la página y hace `fetch()` a la misma API VTEX. Parser VTEX compartido con Newsport. Condiciones:
  - verificar y documentar que robots.txt no prohíbe los paths de API usados (si los prohíbe, frenar y avisar);
  - **una sola sesión de navegador por corrida**, reutilizada para todas las búsquedas;
  - cualquier desafío de Cloudflare ("verify you are human", captcha, interstitial) → `blocked`, sin intentar resolverlo.
  - **Frecuencia: `min_interval_hours: 6`** en `config/stores.yaml` (el modo visible abre una ventana en la Mac; conservador con Cloudflare). Una corrida `blocked` también cuenta. En ventanas de evento manda el intervalo de evento. `run-once --force` lo saltea a mano. **Si Cloudflare desafía también en modo visible: se acepta el `blocked`, no se busca otra forma de entrar.**
  - **Headless queda bloqueado (403 de Cloudflare en la home); hace falta Chrome visible** (`headless: false` en `config/stores.yaml`). ⇒ **La Fase 6 (Docker) va a necesitar Xvfb** o una sesión gráfica.
  - La búsqueda `ft=` de VTEX con varias palabras pierde resultados en nike.com.ar: usar términos de una palabra (`alphafly`, `vaporfly`).
- **adidas.com.ar:** **sin collector automático.** Precio de referencia, en orden de prioridad:
  1. `manual_capture`: un userscript lee la página que **yo** abrí a mano (nunca hace requests propios) y lo envía a un capture-server en 127.0.0.1 con token y deduplicación de 10 min. Vale durante `manual_capture_ttl_days` (default 7).
  2. Tienda oficial de adidas en Mercado Libre (API oficial).
  3. Máximo `ListPrice` entre revendedores para el mismo código.

  Toda alerta indica la fuente de la referencia y su antigüedad. Los "empujones" por Telegram son solo mensajes con links: el sistema nunca abre adidas.com.ar por su cuenta.
- **Dexter / moov / stockcenter:** un único collector SFCC (`collectors/sfcc.py`) que lee HTML permitido con httpx. El HTML es idéntico en las tres tiendas; lo configurable está en `sfcc:` de `stores.yaml`.
  - Búsqueda `/buscar?q=` con paginación `&start=N&sz=M`. El "ver más" del sitio usa `Search-UpdateGrid` y no se usa.
  - El marcador "No encontramos resultados…" descarta el relleno de Dexter.
  - Filtro por tile antes de pedir la PDP: código mapeado, o título con el término y sin "Mujer".
  - PDP acotada a `.product-detail`, porque los recomendados traen sus propios precios. Venta `.sales > .value`, lista `.strike-through.list .value` y género en la ficha.
  - Stock: `li` sin `disabled`, sin cantidad.
  - `get_text` rechaza cualquier path con `demandware.store` antes de consultar robots.
- **Mercado Libre:** API oficial, solo publicaciones de tiendas oficiales. Primero verificar qué endpoints requieren OAuth.

## Arquitectura
- `src/running_deals/`: `config` (pydantic), `domain`, `codes`, `money`, `sizing`, `http/` (limitador por dominio, robots.txt con comodines, detección de bloqueo y transportes httpx/Playwright con `get_json`/`get_text`), `collectors/` (`common.py` con la clasificación compartida, `vtex.py` y `sfcc.py`), `storage/` (Protocol `Storage` + SQLite + bronze `.json.gz`/`.html.gz`), `runner.py` (collector según `platform`) y `cli.py`.
- Los collectors solo extraen y normalizan. La clasificación por código produce `mapped`, `unmapped` (con snapshots y `suggested_model`) o descartado (mujer, otra variante, el título no contiene el término o `exclude_terms`).
- VTEX: seller con `sellerDefault`; si no hay, el primero con `IsAvailable`. Los conflictos entre sellers se reportan y no se resuelven con ninguna regla. `promo_tags` guarda Teasers/PromotionTeasers/DiscountHighLight/GiftSkuIds/BuyTogether/RewardValue/clusterHighlights sin calcular precios.
- `price_snapshots` es append-only (triggers). Una búsqueda por término y por corrida; los listings conocidos que no aparecen se consultan por `linkText`.
- Tests: transporte falso (`tests/conftest.py`) sobre fixtures reales (`.json.gz`). Ninguno toca la red.

## Talles
- Talle de referencia: adidas Terrex Agravic Speed 2, AR 43 / UK 10 / **US 10.5**.
- **adidas: match directo de etiqueta, sin tablas ni heurísticas.** Un snapshot de adidas es mi talle si `size_raw`, en el sistema de la tienda, coincide con mi etiqueta en ese sistema (`target_sizes.adidas = {match: label, ar: ["43"], uk: ["10"], us: ["10.5"]}`) → `size_us = 10.5`. El resto de los talles queda en NULL. Formatos no comparables (fracciones `43 1/3`, combinados, mujer) → NULL + `size_issues` en el informe de la corrida.
- Nike: largo de pie en cm según la tabla oficial de adidas para hombre (US 10.5) → talle US de Nike para ese **largo de pie** (no el "CM" de la caja) según la tabla oficial de Nike. Si cae entre dos talles, se siguen los dos. **Confirmado: US 10.5 y 11.** Documentado en `docs/sizing.md`.
- Clave canónica: `size_us` (hombre). Siempre se guardan también `size_raw` y `size_system` (AR/US/UK/CM).
- Conversión por tienda:
  - Nike: viene en US.
  - Dabra (Dexter/moov/stockcenter): adidas por match de etiqueta AR (si el tooltip de ese talle contradice la etiqueta, NULL + reporte). Nike por el US del tooltip de cada talle (el AR puede venir combinado, como `38-38.5`). Sin US claro, NULL + reporte.
  - Newsport: heurística "sufijo del RefId = US×10". **Validada para Nike** contra la tabla AR oficial de nike.com.ar, solo en productos de hombre/unisex (en mujer el sufijo es US de mujer). No se usa para adidas (match de etiqueta). Ver `docs/sizing.md`.
  - La guía de nike.com.ar rotula como "largo del pie" el CM de **caja**: para el largo de pie se usa nike.com (`foot_length_cm`).
- Si un talle no se puede convertir con certeza → `size_us = NULL`, y ese snapshot no participa de las alertas.
- Reglas y alertas: **solo sobre mis talles con stock**. El precio puede variar por talle.

## Modelos (solo hombre)
- Nike: Alphafly 3 (+ Electric, SE), Vaporfly 4, Vomero Premium.
- adidas: Adios Pro 4, Adios Pro 5, Evo SL, Evo SL 2, Evo SL ATR. **Boston 13 no.**
- El match es **siempre por código de artículo, nunca por nombre** (cuidado con Evo SL / SL 2 / SL ATR y Vomero Premium / Plus / 18). Un listing sin código queda sin asignar y se reporta. Si un modelo no existe en ninguna tienda argentina, avisar y dejarlo comentado.

## Reglas de ofertas (`config/rules.yaml`, Fase 5)
- Arranque en frío (< 21 días de historia): descuento ≥ 30% sobre `list_price`, siempre que ese `list_price` coincida (±5%) con la referencia oficial o con otra tienda para el mismo código.
- Mínimo histórico de 90 días; descuento ≥ 20% contra la mediana de 60 días; comparación contra la referencia oficial (con fuente); flag de descuento inflado; precio con banco mostrado aparte.
- Cambio de generación (informativo): Pro 4 → Pro 5, Evo SL → Evo SL 2. Se marca cuando baja el modelo anterior desde que apareció el nuevo.
- **Agrupación de alertas (pedido para la Fase 5, todavía sin implementar):** Dexter y stockcenter comparten catálogo y precios. Las alertas se agrupan por **código + talle + precio**. Si el mismo precio aparece en varias tiendas Dabra, se manda **una sola alerta** que lista las tiendas ("Dexter / stockcenter") con sus links.

## Convenciones de datos
- Precios en **centavos enteros** (VTEX manda floats en pesos: convertir con `Decimal`). UTC en la base; se muestran en `America/Argentina/Cordoba`.
- Códigos canónicos: Nike `AA0000-000`, adidas `AA0000`, en mayúsculas. Dabra antepone un prefijo de marca (`AD`, `NI`) que se quita. Newsport manda los de Nike sin guion.
- Payload crudo en `data/raw/{store}/{date}/*.json.gz` (bronze) y tablas normalizadas (silver) detrás de la interfaz `Storage`.
