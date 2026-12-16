// Extracción pura (sin GM_*, sin red): extractPage(document, location) -> resultado.
// Se testea con el Chrome de Playwright sobre fixtures (tests/test_userscript.py), con el JS de la
// página desactivado y toda la red abortada.
//
// Privacidad: el payload se arma copiando SOLO claves permitidas a objetos nuevos. Antes de
// devolverlo se busca cualquier cosa con forma de email o claves de usuario/carrito; si aparece,
// no se envía nada (Python repite el mismo chequeo del otro lado).

const RD_VERSION = "0.1.0";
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
const RD_EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+/;

const RD_PRODUCT_KEYS = ["sku", "productID", "name", "color"];
const RD_OFFER_KEYS = ["price", "lowPrice", "highPrice", "priceCurrency", "availability", "itemCondition"];

// Selectores del DOM visible (precios y talles). Se ajustan con los fixtures reales.
const RD_SALE_SELECTORS = [
  '[data-testid="main-price"]', '[data-testid="sale-price"]',
  ".gl-price-item--sale", ".gl-price-item:not(.gl-price-item--crossed)",
];
const RD_LIST_SELECTORS = [
  '[data-testid="original-price"]', '[data-testid="strikethrough-price"]',
  ".gl-price-item--crossed", "del", "s",
];
const RD_SIZE_SELECTORS = [
  '[data-testid="size-selector"] button', '[data-auto-id="size-selector"] button',
  'button[data-testid*="size"]', ".size-selector button",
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

// Campos de producto elegidos del blob embebido. Hasta tener los fixtures reales no se usa:
// devolver null es seguro (Python usa JSON-LD + DOM).
function rdEmbedded(doc) {
  return null;
}

function rdFirst(doc, selectors, max) {
  for (const sel of selectors) {
    const t = rdText(doc.querySelector(sel), max);
    if (t) return t;
  }
  return null;
}

function rdDom(doc) {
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
    embedded: rdEmbedded(doc),
    dom: rdDom(doc),
  };
  const personal = rdPersonalDataReason(payload);
  if (personal) return { status: "personal", reason: personal };
  return { status: "ok", payload: payload };
}
