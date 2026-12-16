// Espera, envío a Supabase y badge. Lo único que hace requests: GM_xmlhttpRequest a tu
// proyecto de Supabase (@connect supabase.co). Nunca a adidas.com.ar.

const RD_CFG_URL = "rd_supabase_url";
const RD_CFG_KEY = "rd_publishable_key";
const RD_SENT = "rd_sent"; // {url|precio: ms} para no reenviar lo mismo en 10 min
const RD_DEDUP_MS = 10 * 60 * 1000;
const RD_WAIT_MS = 15000;
const RD_PROJECT_RE = /^https:\/\/[a-z0-9]{20}\.supabase\.co$/;

function rdBadge(text, ok) {
  const old = document.getElementById("rd-capture-badge");
  if (old) old.remove();
  const el = document.createElement("div");
  el.id = "rd-capture-badge";
  el.textContent = text;
  el.style.cssText = [
    "position:fixed", "right:16px", "bottom:16px", "z-index:2147483647",
    "padding:8px 12px", "border-radius:8px", "font:13px/1.3 -apple-system,sans-serif",
    "color:#fff", "box-shadow:0 2px 8px rgba(0,0,0,.3)", "pointer-events:none",
    "background:" + (ok === true ? "#1b7f3b" : ok === false ? "#b42318" : "#444"),
  ].join(";");
  document.documentElement.appendChild(el);
  setTimeout(() => el.remove(), 8000);
}

function rdConfigure() {
  const current = GM_getValue(RD_CFG_URL, "");
  const url = prompt("running-deals: URL del proyecto de Supabase (https://<ref>.supabase.co)", current);
  if (url === null) return;
  const clean = url.trim().replace(/\/+$/, "");
  if (!RD_PROJECT_RE.test(clean)) {
    alert("URL inválida: tiene que ser https://<ref de 20 letras>.supabase.co");
    return;
  }
  const key = prompt("running-deals: publishable key (sb_publishable_…)", "");
  if (key === null) return;
  const k = key.trim();
  if (k.startsWith("sb_secret_")) {
    alert("Esa es una secret key (saltea RLS). Usá la publishable: sb_publishable_…");
    return;
  }
  if (!k.startsWith("sb_publishable_")) {
    alert("La key tiene que empezar con sb_publishable_");
    return;
  }
  GM_setValue(RD_CFG_URL, clean);
  GM_setValue(RD_CFG_KEY, k);
  rdBadge("running-deals: configurado ✓", true);
}

function rdWaitReady() {
  return new Promise((resolve) => {
    if (rdReady(document, location)) return resolve(true);
    const obs = new MutationObserver(() => {
      if (rdReady(document, location)) {
        obs.disconnect();
        clearTimeout(timer);
        resolve(true);
      }
    });
    const timer = setTimeout(() => {
      obs.disconnect();
      resolve(false);
    }, RD_WAIT_MS);
    obs.observe(document.documentElement, { childList: true, subtree: true, characterData: true });
  });
}

function rdPriceKey(p) {
  const prod = p.jsonld[0];
  const offer = prod && (Array.isArray(prod.offers) ? prod.offers[0] : prod.offers);
  return p.url + "|" + ((offer && offer.price) || p.dom.sale_text || "?");
}

function rdRecentlySent(key) {
  const now = Date.now();
  const sent = GM_getValue(RD_SENT, {});
  for (const k of Object.keys(sent)) if (now - sent[k] > RD_DEDUP_MS) delete sent[k];
  GM_setValue(RD_SENT, sent);
  return sent[key] ? Math.max(1, Math.round((now - sent[key]) / 60000)) : 0;
}

function rdMarkSent(key) {
  const sent = GM_getValue(RD_SENT, {});
  sent[key] = Date.now();
  GM_setValue(RD_SENT, sent);
}

function rdSend(p) {
  const base = GM_getValue(RD_CFG_URL, "");
  const key = GM_getValue(RD_CFG_KEY, "");
  if (!base || !key) {
    rdBadge("✗ falta configurar (menú de Tampermonkey → running-deals: configurar)", false);
    return;
  }
  const dedup = rdPriceKey(p);
  const ago = rdRecentlySent(dedup);
  if (ago) {
    rdBadge("• ya enviado hace " + ago + " min", null);
    return;
  }
  GM_xmlhttpRequest({
    method: "POST",
    url: base + "/rest/v1/manual_captures",
    headers: { apikey: key, "Content-Type": "application/json", Prefer: "return=minimal" },
    data: JSON.stringify({
      url: p.url,
      style_code: p.style_code,
      payload: p,
      script_version: p.script_version,
    }),
    timeout: 15000,
    onload: (res) => {
      if (res.status === 201) {
        rdMarkSent(dedup);
        rdBadge("✓ enviado (se procesa en la próxima corrida)", true);
      } else if (res.status === 401 || res.status === 403) {
        rdBadge("✗ clave inválida o sin permiso (HTTP " + res.status + ")", false);
      } else if (res.status === 400 || res.status === 409 || res.status === 422) {
        rdBadge("✗ rechazado por la base (límite o formato)", false);
      } else {
        rdBadge("✗ error HTTP " + res.status, false);
      }
    },
    onerror: () => rdBadge("✗ sin conexión con Supabase", false),
    ontimeout: () => rdBadge("✗ sin conexión con Supabase (timeout)", false),
  });
}

async function rdRun() {
  if (!RD_PRODUCT_PATH.test(location.pathname)) return;
  await rdWaitReady();
  const r = extractPage(document, location);
  if (r.status === "blocked") rdBadge("✗ página de bloqueo, no se envió", false);
  else if (r.status === "personal") rdBadge("✗ datos personales detectados, no se envió", false);
  else if (r.status === "ok") rdSend(r.payload);
}

GM_registerMenuCommand("running-deals: configurar", rdConfigure);
// adidas.com.ar navega sin recargar: una captura por producto visto (cambio de URL).
let rdLastPath = null;
function rdTick() {
  if (location.pathname !== rdLastPath) {
    rdLastPath = location.pathname;
    rdRun();
  }
}
rdTick();
setInterval(rdTick, 1000);
