# Fase 0: discovery (2026-12-15)

Relevamiento hecho con Playwright usando el Google Chrome local (`channel="chrome"`), en modo visible, con un perfil temporal limpio y desde una IP residencial. La navegación fue secuencial, con 3 a 6 s de jitter. Lo complementé con requests directos (curl) solo a endpoints que robots.txt permite. El script está en `scripts/discovery.py`. Las respuestas crudas quedaron en `discovery-out/` (ignorado por git) y las representativas en `tests/fixtures/`.

## Resumen

| Tienda | Plataforma | Estado | Estrategia recomendada para el collector |
|---|---|---|---|
| newsport.com.ar | VTEX (IO) | ✅ ok, sin anti-bot | **httpx** directo a `/api/catalog_system/pub/products/search` |
| nike.com.ar | **VTEX (IO)** detrás de **Cloudflare** | ✅ ok con navegador / ❌ 403 con curl | **Playwright**: se abre la home y la API VTEX se llama con `fetch()` desde la página |
| adidas.com.ar | SFCC + Akamai | ❌ **blocked**, incluso con Chrome real | Marcar `blocked`. Alternativa: tomar el precio de adidas de los revendedores o de Mercado Libre (Fase 5) |
| dexter.com.ar | SFCC (grupo Dabra) | ✅ ok, sin anti-bot | **httpx** sobre el HTML: búsqueda `/buscar?q=` y página de producto (JSON-LD + markup de talles) |
| moov / stockcenter | SFCC (mismo código que Dexter) | ✅ ok | El mismo collector que Dexter, parametrizado por dominio |

## Discrepancias con lo que suponía el prompt

1. **Nike no es una plataforma desconocida: es VTEX.** Tiene la misma API pública que Newsport, pero detrás de Cloudflare: curl recibe 403 hasta en `robots.txt` y Chrome con Playwright pasa sin challenge. *Propuesta:* collector VTEX compartido con dos "transportes": httpx para Newsport y `page.evaluate(fetch)` en Playwright para Nike.
2. **adidas está bloqueado por Akamai incluso con un navegador real visible**, tanto en la home como en una URL directa de producto (`/zapatillas-adizero-adios-pro-4/JP6623.html`). Hice un solo reintento, 60 s después. El bloqueo devuelve **HTTP 200** con una página de error ("Unfortunately we are unable to give you access…"), así que **la detección tiene que mirar el contenido además del status**. Además, robots.txt prohíbe `/search?*`, `/api/search/product/*` y `/api/products/*/availability`, así que aunque no hubiera bloqueo, la búsqueda y el stock no se podrían usar. *Propuesta:* dejar el collector de adidas implementado como "intento + `blocked`", que es lo que pide la Fase 2, y usar como referencia oficial de adidas el precio de los revendedores (hoy Newsport y Dexter tienen el Adios Pro 4 al mismo precio, $499.999) o Mercado Libre en la Fase 5.
3. **Dexter: robots.txt prohíbe `/on/demandware.store`**, que es donde están los endpoints AJAX de SFCC (`Search-ShowAjax`, `Product-Variation`, etc.). No los voy a usar. Toda la información necesaria está en el HTML de páginas permitidas: `/buscar?q=` y `/{slug}/{CODE}.html`.
4. **Dexter y Moov no venden Alphafly.** La búsqueda devuelve "No encontramos resultados para la palabra que ingresaste." y muestra productos genéricos de relleno. El collector tiene que detectar ese marcador para no tomar el relleno como resultado.
5. **El precio puede variar por talle.** En Nike, FN7673-900 tiene un solo talle a $264.999 y el resto a $529.999. Esto confirma que el modelo `price_snapshots` por talle es necesario.
6. **Existe Adios Pro 5** (KI8294, KJ7040, etc.) y también Alphafly 3 *Electric* y *SE*. Los dejé comentados en `config/tracked.yaml` para que elijas.

---

## newsport.com.ar: VTEX

- **robots.txt:** prohíbe `/img/*`, `/account/*`, `/login/*`, `/checkout/*`, `/busca/*`, `/quick-view/*` y `/espiar/*`. **No prohíbe `/api/`.**
- **Bloqueo:** ninguno, ni con curl ni con el navegador.
- **Endpoints útiles:**
  - Búsqueda: `GET /api/catalog_system/pub/products/search?ft={term}&_from=0&_to=49`. Devuelve una lista de productos con todos los SKU. Paginación con `_from`/`_to` (máximo 50).
  - Por código: `GET /api/catalog_system/pub/products/search?fq=alternateIds_RefId:{code}` (lo probé en Nike, que tiene la misma API).
  - Producto por slug: `GET /api/catalog_system/pub/products/search/{linkText}/p`. Es la que usa el sitio en la PDP.
  - Intelligent Search: `GET /api/io/_v/api/intelligent-search/product_search/?query={term}&count=50&page=1&locale=es-AR&hideUnavailableItems=false`. Trae `priceRange` resumido y es útil para `discover`. Para el `snapshot` conviene `catalog_system`, porque trae el detalle por SKU.
- **Campos** (por producto → `items[]` → `sellers[0].commertialOffer`):

  | Concepto | Campo | Formato |
  |---|---|---|
  | precio de venta | `Price` | float en **pesos** (`519999.0`) → convertir a centavos con `Decimal` |
  | precio de lista | `ListPrice` | float en pesos |
  | stock | `AvailableQuantity` | int. **Parece tener tope en 10**, así que es un indicador y no un stock real |
  | talle | `items[].name` / `items[].Talle[0]` | **AR** con coma decimal: `"43,5"` |
  | código | `productReference` | `HF7357900` (Nike **sin guion**), `JS2579` (adidas) |
  | código por talle | `items[].referenceId[0].Value` | `"HF7357900 - 100"`: el sufijo es un **código de talle = US × 10** (ver Talles) |
  | otros | `link`, `productName`, `brand`, `Color`, `Género`, `items[].ean` | |

- **Cuotas:** `commertialOffer.Installments[]` trae los planes por medio de pago. Puede servir para la regla 5.
- **Fixtures:** `newsport/catalog_product_hf7357900.json`, `catalog_search_ft_alphafly.json`, `catalog_search_ft_adios_pro.json` (recortado a 3 productos) e `intelligent_search_alphafly.json`.

## nike.com.ar: VTEX + Cloudflare (Southbay)

- **robots.txt** (leído con el navegador): igual que Newsport (plantilla VTEX). **`/api/` está permitido.** Comentario: `# www.nike.com.ar robots.txt -- just crawl it.`
- **Bloqueo:** **curl → 403 de Cloudflare** ("Attention Required! | Cloudflare"). Con Chrome y Playwright en modo visible: home, búsqueda, PDP y API respondieron 200 sin challenge.
- **Endpoints:** los mismos de VTEX. Los probé con `fetch()` desde la página y todos dieron 200:
  - `/api/catalog_system/pub/products/search?ft=alphafly` → 5 productos.
  - `/api/catalog_system/pub/products/search?fq=alternateIds_RefId:FD8311-300` → 1 producto. **Sirve para `snapshot` por código.**
  - `/api/io/_v/api/intelligent-search/product_search/?query=alphafly…`
  - La búsqueda del sitio es `/{term}?_q={term}&map=ft`. La PDP es `/{slug}-{code}/p` y trae el estado VTEX embebido en `__STATE__`, pero no hace falta usarlo.
- **Diferencias con Newsport:**
  - `productReference` viene **con guion**: `FD8311-300`.
  - Talle en `items[].talle[0]`, en **US**: `"9.5"`. En unisex viene `"H 5.5 / M 7"` (US hombre / US mujer). `items[].name` = `"Talle: 9.5 Color: Verde"`.
  - `referenceId` es el **EAN**, no código+talle.
  - Hay descuentos reales hoy: FD8311-800 a $344.499 (lista $529.999) y FN7673-900 en un solo talle a $264.999.
- **Fixtures:** `nike/catalog_search_ft_alphafly.json` (3 productos), `catalog_search_fq_refid_fd8311-300.json`, `intelligent_search_alphafly_trimmed.json` y `blocked_cloudflare_403.html`.

## adidas.com.ar: SFCC + Akamai → `blocked`

- **robots.txt** (lo pude leer con el navegador en el primer request): prohíbe `/on/demandware.store/…`, `/search?*`, `/api/search/product/*`, `/api/products/*/availability`, `/_bm/_data`, `*/account/*`, etc. Permite `/*/*.html*` (PDP).
- **Bloqueo:** curl → 403 con la página WAF de Akamai. Chrome visible → **HTTP 200 con la página de bloqueo** ("Reference Error: …"), tanto en la home como en la PDP directa de JP6623. No intenté nada más.
- **Marcadores para detectar el bloqueo:** `unable to give you access to our site` y `Reference Error:`.
- **Fixtures:** `adidas/robots.txt`, `blocked_akamai_200.html` y `blocked_akamai_curl_403.html`.

### Página de producto vista a mano (Fase 3, 2026-12-16)

En el Chrome del usuario, sin automatizar, la PDP del Adios Pro 4 (JP6623) cargó sin bloqueo. Estructura del DOM renderizado, guardada con `copy(document.documentElement.outerHTML)` y recortada con `scripts/trim_adidas_fixture.py` en `adidas_manual/product_adios_pro_4.html.gz`:
- **Next.js**, con clases CSS modules hasheadas (`product-description_product-price__ZlQUS`). Los selectores van por prefijo: `[class*="…"]`.
- **JSON-LD:** un nodo `OnlineStore` y un nodo `Product`.
  - El `Product` trae `sku`, `name`, `color`, `brand`, `category` y `offers`; también `review` (nombres de terceros), `image`, `videos` y `description`.
  - `offers` es un `Offer` con `price` numérico, `priceCurrency: ARS` y `availability: "InStock"`, sin el prefijo de schema.org.
- **Precio visible:** `[class*="product-description_product-price"] [data-testid="main-price"]` → `"Precio$ 499.999"`. Es único en la página; los recomendados tienen su propio `main-price` fuera de ese bloque.
- **Con descuento** (Superstar II IH9318, -20 %, y Supernova Ease JQ2512, -30 %): `main-price` → `"Precio de venta$ 175.999"`.
  - El tachado es `[data-testid="original-price"]` con dos spans: `<span>$ 219.999 Precio original</span>` y `<span data-testid="discount-text">-20%…Descuento</span>`. Se toma **solo el primer span**: el badge no es parte del precio.
  - En el blob, `pricing_information` = `{currentPrice: 175999, standard_price: 219999}`, igual que el DOM.
  - El JSON-LD trae el precio de venta (`price: 175999`).
- **Talles:** `[class*="size-selector_sizes"] button[role="radio"]`.
  - La etiqueta es AR con el UK entre paréntesis: `43 (UK 10)`. Coincide con la etiqueta del usuario en los dos sistemas.
  - Un talle agotado lleva la clase `…size--unavailable…` y un `aria-label` "no está disponible".
- **`__NEXT_DATA__`** (~550 KB): la query `/api/products/JP6623` de `dehydratedState` trae `pricing_information.currentPrice/standard_price`, `attribute_list.gender` (`M`) y `variation_list[].size`, sin disponibilidad.
  - La disponibilidad sale de `/api/products/*/availability`, que robots.txt prohíbe. El sistema nunca la pide: solo se lee lo que la página ya muestra en el DOM.
- **Otros colores del modelo** (sección "Colores", 3 en el Adios Pro 4): cada color es **otro código de artículo**.
  - **En `__NEXT_DATA__`:** la misma query del producto trae `product_link_list` con una entrada por color.
    - Campos: `type: "color-variation"`, `productId` (JR7088, KJ7036), `url`, `default_color` ("Cloud White / Lucid Orange / Lucid Red"), `search_color` ("Blanco"), `pricing_information.standard_price`, `price_information: [{value, type: "original"}]`, `badge_text` e imágenes.
    - **No trae talles ni stock** de los otros colores.
    - Sin descuento no aparece `currentPrice`.
    - **Todavía sin confirmar:** cómo viene un color *rebajado* en `product_link_list`. Desde el marrón rebajado, el beige aparece a precio completo, lo cual es correcto. La página del beige se guardó después de navegar sin recargar, así que su blob era el del marrón. El userscript acepta `currentPrice`, `sale_price` o una entrada `type: "sale"`.
  - **En el DOM:** `[data-testid="color-variation-link"] a[href]` con el código en la URL y la imagen con `alt="Color del artículo: <nombre>"`, sin precios. No se usa.
  - **El color propio:** `attribute_list.color` ("Green / Aurora Plum / Powder Plum") y `color` en el JSON-LD ("Verde").
  - **Qué hace el sistema:** guarda cada color como su propio listing de `adidas_manual`, con un snapshot `size_raw="*"` (precio sin talle; no entra en alertas) y el nombre en `listings.color_name`. Clasifica por código; si no está mapeado, sugiere el modelo de la página. Los talles y el stock de un color salen solo de su propia página.
- **Carrito y wishlist:** `window.__ECOM_BAG__` tiene `emailAddress` y `billingAddress` (vacíos sin sesión) y `window.__ECOM_WISHLIST__` tiene `userWishlistId`. El userscript no los lee: el payload es una whitelist.
- **Navegación sin recargar:** al elegir otro color en "Colores", adidas cambia la URL sin recargar la página.
  - El JSON-LD y el DOM se actualizan, pero `__NEXT_DATA__` queda con el producto de la primera carga. En el fixture del beige IH9320 es `query: IH9318`.
  - Por eso el userscript usa el blob **solo si su `id` coincide con el código de la URL**; si no, sigue con el JSON-LD y el DOM, y esa captura no trae los otros colores.
  - Contra un DOM viejo durante la transición: el color marcado en el selector de colores (`[data-testid="color-variation-link"] a[aria-current="page"]`) tiene que ser el de la URL. Si no, la página no está lista y el DOM no se usa.
- **Agotado en todos los talles** (Supernova Ease): no hay botones de talle en el DOM, la oferta del JSON-LD dice `OutOfStock` y el blob trae la lista de talles (`variation_list`).
  - Se guardan todos los talles sin stock, con el precio, y no generan alertas.
- **Talle agotado:** el botón lleva la clase `…size--unavailable…` (y `…unavailable-crossed…` con un SVG que lo tacha).
- **Fixtures** (`adidas_manual/`): `product_adios_pro_4`, `product_evo_sl` (13 colores), `product_sale`, `product_sale_other_color` y `product_sale_soldout`, cada uno como `.html.gz` con su golden `.payload.json`.
  - En todos, la página completa y el recorte dan **el mismo payload** (verificado con `extract.js` en Chrome).

## Nombre del color por tienda (`listings.color_name`)

| Tienda | De dónde sale | Ejemplo |
| --- | --- | --- |
| adidas (captura) | `attribute_list.color` del blob y, si falta, `color` del JSON-LD | `Green / Aurora Plum / Powder Plum` |
| Nike (VTEX) | campo de producto `Color PDP` y, si falta, `items[].color` | `Apenas verde/tintado voltio/hielo volt/abeto negro` |
| Newsport (VTEX) | campo de producto `Color` | `VERDE` |
| Dexter / moov / stockcenter | ficha de la PDP: `<span class="label">Color:</span> Naranja` | `Naranja`, `Gris+Blanco` |

Es solo informativo. La identidad del color es siempre el **código de artículo**: cada color tiene el suyo.

## dexter.com.ar (y moov.com.ar / stockcenter.com.ar): SFCC, grupo Dabra

- **robots.txt:** prohíbe `/on/demandware.store` (todos los controladores AJAX), los parámetros de refinamiento (`pmin`, `pmax`, `prefn*`, `prefv*`, `srule`), carrito, checkout y cuenta. **Permite `/buscar?q=` y las PDP.** Moov y Stockcenter tienen el mismo robots.txt.
- **Bloqueo:** ninguno.
- **Búsqueda:** `GET /buscar?q={term}` es HTML renderizado en el servidor.
  - JSON-LD `ItemList` con las URL de producto.
  - Tiles con `data-pid="{CODE}"` y precio en `<span class="value" content="499999.00">`.
  - **Sin resultados:** el texto `No encontramos resultados para la palabra que ingresaste.` aparece junto con productos de relleno.
- **Producto:** `GET /{slug}/{CODE}.html`.
  - JSON-LD `Product`: `sku`, `mpn` (=CODE), `offers.price` (string `"499999.00"`), `priceCurrency: ARS` y `availability`.
  - Precio en el markup: `.prices .sales .value[content]`. **El precio de lista tachado no aparece en ningún producto relevado hoy, porque ninguno estaba con descuento.** En SFCC suele ser `.strike-through.list .value[content]`. Queda **pendiente de verificar en la Fase 2** con un producto rebajado.
  - Talles: `<li class="variation-attribute-size [disabled] wrapper" data-sku="{CODE}_{UK}_1" data-attr-value="{AR}">` con un tooltip `US / UK / EU / CM`.
    - **Stock** = el `li` no tiene la clase `disabled`. No hay cantidad. `variation-available` indica si el talle está *seleccionado*, no la disponibilidad.
    - **El talle del `data-sku` es UK** (adidas). Ejemplo: AR 41 → `data-sku=ADKI4780_8.5_1`, tooltip US 9 / UK 8.5 / EU 42 / CM 26.3.
- **Código de artículo:** CODE = **prefijo de marca + código del fabricante**: `AD` + `KI4780` (adidas), `NI` + `HJ9198-003` (Nike), `PU` + … (Puma), `UA`, `ON`. Regex propuesto: `^(AD|NI|PU|UA|ON)([A-Z0-9]+(?:-[0-9]{3})?)$`.
- **Fixtures:** `dexter/product_adki4780.html.gz`, `search_adios_pro.html.gz`, `search_no_results_alphafly.html.gz` y `stockcenter/product_adkj7042.html.gz`.

---

## Códigos de artículo: normalización propuesta

| Origen | Ejemplo crudo | Canónico |
|---|---|---|
| nike.com.ar `productReference` / URL `…-fd8311-300/p` | `FD8311-300` | `FD8311-300` |
| newsport (Nike) | `HF7357900`, URL `…-hf7357900/p` | `HF7357-900` (regex `^([A-Z]{2}\d{4})-?(\d{3})$`) |
| newsport (adidas) | `JS2579` | `JS2579` |
| Dabra | `ADKI4780`, `NIHJ9198-003` | sacar el prefijo de marca → `KI4780`, `HJ9198-003` |
| adidas.com.ar URL | `/…/JP6623.html` | `JP6623` |

Nike: `^[A-Z]{2}\d{4}-\d{3}$`. adidas: `^[A-Z]{2}\d{4}$`. Todo en mayúsculas.

## Talles

| Tienda | Sistema que expone | Cómo llegar a US |
|---|---|---|
| nike.com.ar | **US** directo (`"9.5"`, unisex `"H 9 / M 10.5"`) | directo. En unisex, tomar `H` |
| newsport | **AR** (`"43,5"`) + sufijo del RefId | **sufijo/10 = US**. Validado en adidas contra la tabla de Dexter en 3 talles (AR 41 → 90 = US 9, AR 41,5 → 95 = US 9.5, AR 43 → 105 = US 10.5). En Nike es consistente con la tabla habitual (AR 43 → 100 = US 10), pero **falta validarlo contra la tabla oficial** |
| dexter / stockcenter | **AR** + tooltip US/UK/EU/CM + UK en `data-sku` | US directo del tooltip |
| adidas.com.ar | bloqueado | n/a |

⚠️ El AR **no es comparable entre marcas**: Nike AR 43 = US 10 y adidas AR 42 = US 10. Por eso conviene normalizar con los datos que da cada tienda (sufijo o tooltip) y no con una tabla AR genérica. Si un talle no se puede derivar, `size_us = NULL`.

## Pendientes para vos

1. Completar `user.sizes` en `config/tracked.yaml`.
2. Elegir si sumar Alphafly 3 Electric / SE, Adios Pro 5 y otros Adizero (están comentados).
3. Aprobar el enfoque para Nike (Playwright + `fetch` a la API VTEX desde la página) y para adidas (`blocked` + precio de referencia desde revendedores o ML).
4. Confirmar si Moov y Stockcenter entran como tiendas, ya que salen casi gratis con el collector de Dexter.

---

## Fase 1: modelos (solo hombre/unisex) y dónde aparecen (2026-12-15)

Búsqueda `ft=` en la API VTEX de Newsport (httpx) y de Nike (`fetch()` desde la página). Dabra (Dexter) sale de la Fase 0; moov y stockcenter se relevan en la Fase 2.

| Modelo | Código | Género | nike.com.ar | newsport | dexter |
|---|---|---|---|---|---|
| Alphafly 3 | FD8311-300, FD8311-800 | H | ✅ | | |
| Alphafly 3 | FD8315-100 | Unisex | ✅ | | |
| Alphafly 3 | HF7357-900 | H | | ✅ | |
| Alphafly 3 Electric | FN7673-900 | Unisex | ✅ | | |
| Alphafly 3 SE | IR2312-600 | H | ✅ | | |
| Vaporfly 4 | IQ3418-399 | H | ✅ | ❌ (Newsport no tiene Vaporfly) | |
| Vaporfly 4 | HF6412-601, HF6412-001 | Unisex | ✅ | | |
| Vomero Premium | HQ2050-002, IR2168-003 | H | ✅ | solo mujer (HM5973606) | |
| Adios Pro 4 | JP6623, JS2579, KJ7036 | H | — | ✅ | |
| Adios Pro 4 | KH7343 | H | — | ✅ | ✅ |
| Adios Pro 4 | KI4780 | H | — | | ✅ |
| Adios Pro 5 | KI8294 | H | — | ✅ | |
| Adios Pro 5 | KJ7040 | H | — | | ✅ |
| Evo SL | KI4828, KI9874, KH9575, KI4803, KI3381 | H | — | ✅ | |
| Evo SL | KI9873 | H | — | | ✅ |
| Evo SL 2 | KK3189, KK3188 | H | — | ✅ | |
| Evo SL ATR | KI7833 | H | — | ✅ | |

Nombres parecidos que **no** son estos modelos: Evo SL Exo (KI4763, KI4764, KJ0430), Evo SL Wove (JR1912; *2026-12-16: adidas.com.ar lo publica como "Zapatillas Adizero EVO SL", género M, y quedó mapeado al Evo SL; los Woven/Tejidas son JR2024 y JR4728, modelo aparte*), Evo SL Zip (KH9623), Zoom Vomero 5 Premium (IH1344-300), Vomero Plus, Vomero 18 y Alphafly Next Nature (DB0129-001). **Dudoso:** KJ0774, "Zapatillas Adidas Running Evo Sl Hombre" en Newsport. No dice "Adizero" y cuesta $289.999 en vez de $279.999. No lo mapeo: queda `unmapped` para que decidas con `map-code`.

**Sellers y promos:** en todos los productos relevados hay un solo seller (`sellerDefault: true`). Los campos de promoción (`Teasers`, `PromotionTeasers`, `DiscountHighLight`, `GiftSkuIds`, `BuyTogether`, `RewardValue` y `clusterHighlights` del producto) existen pero hoy vienen vacíos.

**Otros campos útiles:** `commertialOffer.IsAvailable` y `GetInfoErrorMessage` ("no tiene inventario") en los talles sin stock. `PriceToken` es un JWT de sesión que no se usa.

## robots.txt de nike.com.ar y paths de API (verificado)

`tests/fixtures/nike/robots.txt` solo prohíbe `/img/*`, `/account*`, `/login*`, `/checkout*`, `/busca/*`, `/quick-view/*` y `/espiar/*`. Paths que usa el collector, **todos permitidos** (lo cubre `tests/test_robots.py`):
- `/` (home, para abrir la sesión del navegador)
- `/api/catalog_system/pub/products/search?ft=…&_from=…&_to=…`
- `/api/catalog_system/pub/products/search/{linkText}/p`

## Fase 1: resultados en vivo (2026-12-15)

- **Newsport con httpx y User-Agent honesto** (`running-deals/0.1 (seguimiento personal de precios, baja frecuencia)`): OK. 8 búsquedas + robots.txt = 9 requests, ~50 s con el limitador. 15 listings y 193 snapshots.
- **Nike headless** (Chrome con `channel="chrome"`, nuevo modo headless, sin stealth ni cambios de user agent): **bloqueado**. Cloudflare devolvió **403 en la home**, en el primer request. No reintenté.
- **Nike visible** (misma configuración, `headless: false`): OK. Home + robots.txt + 3 búsquedas = 5 requests, ~26 s. 10 listings y 143 snapshots. Queda `headless: false` en `config/stores.yaml`. **El modo visible es indispensable**, así que la Fase 6 (Docker) va a necesitar Xvfb o una sesión gráfica.
- **Búsqueda `ft=` con varias palabras en nike.com.ar:** pierde resultados. `ft=alphafly 3` trae 3 productos de 5 y faltan justo los FD8311 que se llaman "Nike Alphafly 3". `ft=vaporfly 4` trae 1 de 3. En Newsport la misma búsqueda se comporta como un OR amplio. Por eso los términos de Alphafly y Vaporfly pasaron a una sola palabra (`alphafly`, `vaporfly`). El match sigue siendo por código y el filtro de título descarta el resto.
- Los listings mapeados que alguna vez se vieron y no salen en una búsqueda se consultan igual por `/api/catalog_system/pub/products/search/{linkText}/p`.

## Fase 2: discovery corto de moov y stockcenter (2026-12-15)

httpx secuencial con el User-Agent honesto del proyecto, robots.txt consultado antes de cada path y 5-8 s entre requests. En total fueron unos 25 requests entre las tres tiendas.

- **robots.txt:** sin cambios desde la Fase 0. En las tres está prohibido `/on/demandware.store` y los refinamientos (`pmin`, `pmax`, `prefn*`, `prefv*`, `srule`). Solo Dexter agrega `*demandware.store*`.
- **El HTML es idéntico en las tres tiendas** (mismo cartridge SFCC): tiles `[data-pid]` con `.pdp-link a`, `.search-result-count` ("N Resultados para …"), JSON-LD `Product`, `li.variation-attribute-size` con tooltip `US / UK / EU / CM`, precios `.prices .sales .value[content]` y ficha con `span.label` "Género:". **No hay diferencias de selectores para parametrizar.** Lo único configurable por tienda es el marcador de "sin resultados", que hoy es el mismo texto.
- **Sin resultados:** `No encontramos resultados para la palabra que ingresaste.` en `.no-results`. Dexter a veces muestra **relleno** (10 tiles de camisetas y ojotas con `alphafly`), aunque no siempre (con `KJ0774`, 0 tiles). moov y stockcenter no muestran relleno. Con el marcador presente se descartan todos los tiles.
- **Otro tipo de "relleno":** en moov, `adios pro` devuelve 24 prendas adidas sin relación (remeras, shorts), **sin el marcador**. moov no vende Adios Pro, y el filtro por título (todas las palabras del término) las descarta.
- **Paginación:** `/buscar?q=…&start=N&sz=M` funciona (stockcenter `running`, 1294 resultados, página 2) y robots lo permite. El "ver más" del sitio usa `Search-UpdateGrid` en `demandware.store`, que **no se usa**. La primera página trae entre 24 y 36 tiles según la tienda; si `.search-result-count` dice que hay más, se pide `start=<tiles vistos>`.
- **Precio tachado ✅:** `.prices .strike-through.list .value[content]`.
  - stockcenter Nike Vomero 17 `NIFB1309-103`: $179.999 (lista $309.999).
  - moov Nike Zoom Vomero 5 `NIHF1553-301`: $239.999 (lista $349.999).
  - El JSON-LD `offers.price` trae el precio de venta. Fixtures: `stockcenter/product_nifb1309-103.html.gz` y `moov/product_nihf1553-301.html.gz`.
- **Talles:**
  - `data-attr-value` = AR. **En Nike viene combinado** en algunos talles (`38-38.5`, `40-40.5`, `42-42.5`, `45-45.5`), pero el tooltip trae un US claro (AR 43 → US 10, AR 43.5 → US 10.5, AR 44 → US 11).
  - Algunos talles grandes **no tienen tooltip** (Nike AR 51.5).
  - adidas: AR simple; AR 43 → tooltip US 10.5 / UK 10 (coincide con tu etiqueta).
  - Stock: `li` sin la clase `disabled`.
- **Género:** ficha `span.label` "Género:" → `Hombre` / `Mujer` (también en el JSON de atributos).
- **Códigos Dabra vistos:** adidas `AD` + `AA0000`, Nike `NI` + `AA0000-000`, Puma `PU` + `313995-06`, On `ON` + `3ME10104-843`, y otras marcas sin prefijo conocido (`MT1244003`, `LOI26400004HNG`, `OLK43245330RJ-NJ`, `SCH150884NAT`).

### Modelos en Dabra (búsquedas del discovery)

| Modelo | dexter | moov | stockcenter |
|---|---|---|---|
| Adios Pro 4 | KH7343, KI4780 | ❌ (solo relleno de prendas) | KH7343, KI4780 |
| Adios Pro 5 | KJ7040 (+ KJ7041/KJ7042 mujer) | ❌ | KJ7040 (+ mujer) |
| Evo SL | KI9873, **JR4728**, **KJ8336** (nuevos, título "Adizero EVO SL Hombre") | ❌ | KI9873, JR4728, KJ8336 |
| Evo SL 2 | KK3189 | ❌ | KK3189 |
| Alphafly / Vaporfly | ❌ sin resultados | ❌ | ❌ |
| Vomero Premium | ❌ (solo Vomero 18/Plus/17) | ❌ (solo Zoom Vomero 5 Premium IH1344-300, otro modelo) | — |

**KJ0774:** **no aparece en ninguna tienda Dabra** (`/buscar?q=KJ0774` → sin resultados en las tres). Caso parecido: **KJ0439** "Zapatillas adidas Adizero Evo Sl" ($299.999, título sin género), que según la ficha de la PDP es de **Mujer**, con talles AR 34.5 a 43.5.

### Fase 2: prueba real (2026-12-15)

Una tienda por vez, httpx con el User-Agent honesto, limitador de 4 s + jitter. Cada path pedido queda logueado (`--log-level DEBUG`, evento `GET`): **ninguno con `demandware.store`**.

| Tienda | Estado | Requests | Tiempo | Listings / snapshots | Unmapped | Talles no comparables |
|---|---|---|---|---|---|---|
| dexter | ok | 17 | 1:40 | 7 / 112 | JR4728, KJ8336 | 0 |
| moov | ok | 10 | 1:01 | 0 / 0 | — | 0 |
| stockcenter | ok | 17 | 1:37 | 7 / 112 | JR4728, KJ8336 | 0 |

- **Requests por tienda:** robots.txt, 8 búsquedas y una PDP por candidato. Las de mujer se descartan por el título del tile sin abrir la PDP, y el relleno nunca se abre.
- **Modelos que no aparecen en Dabra:** Alphafly 3, Vaporfly 4, Vomero Premium y Evo SL ATR, en ninguna de las tres. **moov no tiene ningún modelo seguido**: solo KJ0439, que es de mujer.
- **Unmapped:** **JR4728** y **KJ8336**, "Zapatillas Running adidas Adizero EVO SL Hombre" a $279.999 (el mismo precio que KI9873, que ya está mapeado). Quedan para decidir con `map-code`.
- **Precio tachado:** hoy ningún modelo seguido tiene descuento en Dabra. El parsing está verificado con los fixtures reales de Vomero 17 y Zoom Vomero 5.
- **adidas AR 43 → US 10.5** en todos los productos de Dabra, con el tooltip consistente (US 10.5 / UK 10).
