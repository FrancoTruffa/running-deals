// Extracción pura (sin GM_*, sin red): extractPage(document, location) -> resultado.
// Se testea con el Chrome de Playwright sobre fixtures (tests/test_userscript.py), con el JS de la
// página desactivado y toda la red abortada.
//
// Privacidad: el payload se arma copiando SOLO claves permitidas a objetos nuevos. Antes de
// devolverlo se busca cualquier cosa con forma de email o claves de usuario/carrito; si aparece,
// no se envía nada (Python repite el mismo chequeo del otro lado).

const RD_VERSION = "0.2.0";
const RD_HOST = "www.adidas.com.ar";
const RD_PRODUCT_PATH = /^\/[^/?#]+(?:\/[^/?#]+)*\/([A-Z]{2}\d{4})\.html$/;
// mismos marcadores que src/running_deals/http/blocking.py
const RD_BLOCK_MARKERS = [
  "attention required! | cloudflare",
  "just a moment...",
  "verify you are human",
  "verifica que eres humano",
  "unable to give you access to our site",
  "reference error:",
  "px-captcha",
];
// mismas claves que PERSONAL_KEYS en src/running_deals/capture/payload.py
const RD_PERSONAL_KEYS = [
  "customer", "user", "email", "mail", "account", "cart", "basket", "wishlist",
  "login", "profile", "address", "phone", "token", "session",
];
// dominio con TLD de letras: "paquete@1.2.83" (versiones en los scripts de la página) no cuenta
const RD_EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}/;

const RD_PRODUCT_KEYS = ["sku", "productID", "name", "color"];
const RD_OFFER_KEYS = ["price", "lowPrice", "highPrice", "priceCurrency", "availability", "itemCondition"];

// Selectores del DOM visible, verificados contra la página real (tests/fixtures/adidas_manual/).
// Las clases son CSS modules con hash (product-description_product-price__ZlQUS): se buscan por
// prefijo. El precio se acota al bloque del producto: los recomendados tienen su propio main-price.
const RD_PRICE_BOX = '[class*="product-description_product-price"]';
const RD_SALE_SELECTORS = [RD_PRICE_BOX + ' [data-testid="main-price"]'];
// Tachado (verificado con Superstar II -20%): <div data-testid="original-price"><span>$ 219.999
// Precio original</span><span data-testid="discount-text">-20%…</span></div>. Solo el primer span:
// el badge de descuento no es parte del precio.
const RD_LIST_SELECTORS = [
  RD_PRICE_BOX + ' [data-testid="original-price"] > span:first-child',
  RD_PRICE_BOX + ' [data-testid="original-price"]',
];
// Color marcado en "Colores". adidas navega entre colores sin recargar: si el marcado no es el de
// la URL, el DOM todavía es del producto anterior.
const RD_CURRENT_COLOR = '[data-testid="color-variation-link"] a[aria-current="page"]';
const RD_SIZE_SELECTORS = [
  '[class*="size-selector_sizes"] button[role="radio"]',
  '[data-auto-id="size-selector"] button',
];

function rdText(el, max) {
  if (!el) return null;
  const t = (el.textContent || "").replace(/\s+/g, " ").trim();
  return t ? t.slice(0, max) : null;
}

function rdScalar(v) {
  return typeof v === "string" || typeof v === "number" || typeof v === "boolean";
}

function rdPick(src, keys) {
  const out = {};
  if (!src || typeof src !== "object") return out;
  for (const k of keys) {
    if (rdScalar(src[k])) out[k] = typeof src[k] === "string" ? src[k].slice(0, 200) : src[k];
  }
  return out;
}

function rdIsType(node, type) {
  const t = node && node["@type"];
  return t === type || (Array.isArray(t) && t.includes(type));
}

function rdJsonLdNodes(doc) {
  const nodes = [];
  for (const s of doc.querySelectorAll('script[type="application/ld+json"]')) {
    let data;
    try {
      data = JSON.parse(s.textContent || "");
    } catch (e) {
      continue;
    }
    const queue = Array.isArray(data) ? data.slice() : [data];
    while (queue.length) {
      const n = queue.shift();
      if (!n || typeof n !== "object") continue;
      if (Array.isArray(n["@graph"])) queue.push(...n["@graph"]);
      nodes.push(n);
    }
  }
  return nodes;
}

function rdOffer(o) {
  const out = rdPick(o, RD_OFFER_KEYS);
  if (rdIsType(o, "AggregateOffer")) out["@type"] = "AggregateOffer";
  else if (rdIsType(o, "Offer")) out["@type"] = "Offer";
  return out;
}

// Solo nodos Product, con claves permitidas. Todo lo demás (Person, Organization con datos,
// BreadcrumbList, reviews…) se descarta.
function rdJsonLd(doc) {
  const out = [];
  for (const n of rdJsonLdNodes(doc)) {
    if (!rdIsType(n, "Product")) continue;
    const p = Object.assign({ "@type": "Product" }, rdPick(n, RD_PRODUCT_KEYS));
    if (typeof n.brand === "string") p.brand = n.brand.slice(0, 200);
    else if (n.brand && typeof n.brand.name === "string") p.brand = { name: n.brand.name.slice(0, 200) };
    if (Array.isArray(n.offers)) p.offers = n.offers.slice(0, 10).map(rdOffer);
    else if (n.offers && typeof n.offers === "object") p.offers = rdOffer(n.offers);
    out.push(p);
    if (out.length >= 5) break;
  }
  return out;
}

// Del blob embebido (__NEXT_DATA__ de Next.js) se toma SOLO la query `/api/products/<código>` y,
// de ella, campos de producto copiados a un objeto nuevo. Nada más del blob sale del navegador.
// Si el id no es el de la URL (adidas navega sin recargar y el blob queda del primer producto),
// devuelve null.
function rdNum(v) {
  return typeof v === "number" || typeof v === "string" ? v : null;
}

function rdStr(v, max) {
  return typeof v === "string" && v.trim() ? v.trim().slice(0, max) : null;
}

function rdDropNulls(obj) {
  for (const k of Object.keys(obj)) if (obj[k] === null) delete obj[k];
  return obj;
}

// Precio de una entrada de price_information ([{value, type: "original" | "sale"}]).
function rdPriceOfType(list, type) {
  const hit = Array.isArray(list) ? list.find((e) => e && e.type === type) : null;
  return hit ? rdNum(hit.value) : null;
}

// Otros colores del mismo modelo ("Colores" en la página): cada uno es otro código de artículo.
// La página ya los trae en product_link_list; no se pide nada. Sin talles ni stock (no vienen).
function rdColors(data, code) {
  const out = [];
  for (const v of Array.isArray(data.product_link_list) ? data.product_link_list.slice(0, 20) : []) {
    if (!v || v.type !== "color-variation") continue;
    const other = v.productId;
    if (typeof other !== "string" || !/^[A-Z]{2}\d{4}$/.test(other) || other === code) continue;
    const p = v.pricing_information || {};
    const sale = rdNum(p.currentPrice) ?? rdNum(p.sale_price) ?? rdPriceOfType(v.price_information, "sale");
    const list = rdNum(p.standard_price) ?? rdPriceOfType(v.price_information, "original");
    out.push(rdDropNulls({ code: other, color: rdStr(v.default_color, 120), sale_price: sale, list_price: list }));
  }
  return out;
}

function rdEmbedded(doc, code) {
  const el = doc.getElementById("__NEXT_DATA__");
  if (!el) return null;
  let data;
  try {
    const nd = JSON.parse(el.textContent || "");
    const queries = nd.props.pageProps.dehydratedState.queries;
    const q = queries.find((x) => Array.isArray(x.queryKey) && x.queryKey[0] === "/api/products/" + code);
    data = q && q.state && q.state.data;
  } catch (e) {
    return null;
  }
  if (!data || data.id !== code) return null;
  const pricing = data.pricing_information || {};
  const attrs = data.attribute_list || {};
  const sizes = [];
  for (const v of Array.isArray(data.variation_list) ? data.variation_list.slice(0, 60) : []) {
    if (v && typeof v.size === "string") sizes.push({ label: v.size.slice(0, 20) });
  }
  return rdDropNulls({
    code: code,
    name: rdStr(data.name, 200),
    color: rdStr(attrs.color, 120),
    sale_price: rdNum(pricing.currentPrice),
    list_price: rdNum(pricing.standard_price),
    gender: rdStr(attrs.gender, 20),
    sizes: sizes,
    colors: rdColors(data, code),
  });
}

function rdFirst(doc, selectors, max) {
  for (const sel of selectors) {
    const t = rdText(doc.querySelector(sel), max);
    if (t) return t;
  }
  return null;
}

// Código del color marcado en el DOM, o null si la página no tiene selector de colores.
function rdDomCode(doc) {
  const a = doc.querySelector(RD_CURRENT_COLOR);
  const m = a ? RD_PRODUCT_PATH.exec(a.getAttribute("href") || "") : null;
  return m ? m[1] : null;
}

function rdDom(doc, code) {
  const current = rdDomCode(doc);
  if (current && current !== code) return { sizes: [] }; // DOM de otro color: no se usa
  const sizes = [];
  for (const sel of RD_SIZE_SELECTORS) {
    const buttons = doc.querySelectorAll(sel);
    if (!buttons.length) continue;
    for (const b of buttons) {
      const label = rdText(b, 20);
      if (!label) continue;
      const disabled =
        b.disabled === true ||
        b.getAttribute("aria-disabled") === "true" ||
        /unavailable|disabled|out-of-stock/i.test(b.className || "");
      sizes.push({ label: label, disabled: disabled });
      if (sizes.length >= 60) break;
    }
    break;
  }
  return {
    sale_text: rdFirst(doc, RD_SALE_SELECTORS, 60),
    list_text: rdFirst(doc, RD_LIST_SELECTORS, 60),
    sizes: sizes,
  };
}

function rdBlockReason(doc) {
  const text = ((doc.title || "") + " " + ((doc.body && doc.body.textContent) || ""))
    .slice(0, 200000)
    .toLowerCase();
  for (const m of RD_BLOCK_MARKERS) if (text.includes(m)) return m;
  return null;
}

function rdPersonalDataReason(obj, path) {
  path = path || "$";
  if (Array.isArray(obj)) {
    for (let i = 0; i < obj.length; i++) {
      const r = rdPersonalDataReason(obj[i], path + "[" + i + "]");
      if (r) return r;
    }
  } else if (obj && typeof obj === "object") {
    for (const k of Object.keys(obj)) {
      const low = k.toLowerCase();
      for (const bad of RD_PERSONAL_KEYS) if (low.includes(bad)) return "clave " + bad + " en " + path;
      const r = rdPersonalDataReason(obj[k], path + "." + k);
      if (r) return r;
    }
  } else if (typeof obj === "string" && RD_EMAIL_RE.test(obj)) {
    return "algo con forma de email en " + path;
  }
  return null;
}

// ¿La página ya tiene lo necesario? JSON-LD Product del código de la URL y algún precio.
function rdReady(doc, loc) {
  const m = RD_PRODUCT_PATH.exec(loc.pathname);
  if (!m) return false;
  const products = rdJsonLd(doc);
  const mine = products.find((p) => !p.sku || String(p.sku).toUpperCase() === m[1]);
  const current = rdDomCode(doc);
  if (current && current !== m[1]) return false; // el DOM todavía es del color anterior
  return Boolean(mine) && Boolean(mine.offers || rdFirst(doc, RD_SALE_SELECTORS, 60));
}

function extractPage(doc, loc) {
  const m = RD_PRODUCT_PATH.exec(loc.pathname);
  if (loc.hostname !== RD_HOST || !m) return { status: "not_product" };
  const blocked = rdBlockReason(doc);
  if (blocked) return { status: "blocked", reason: blocked };
  const payload = {
    url: "https://" + RD_HOST + loc.pathname,
    style_code: m[1],
    title: (doc.title || "").slice(0, 300) || null,
    script_version: RD_VERSION,
    captured_at: new Date().toISOString(),
    jsonld: rdJsonLd(doc),
    embedded: rdEmbedded(doc, m[1]),
    dom: rdDom(doc, m[1]),
  };
  const personal = rdPersonalDataReason(payload);
  if (personal) return { status: "personal", reason: personal };
  return { status: "ok", payload: payload };
}
