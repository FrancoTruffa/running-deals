# running-deals

Detector personal de ofertas **reales** de zapatillas de running en tiendas argentinas, **en mi talle**. Sigue precios y stock por talle de unos pocos modelos (Nike Alphafly / Vaporfly / Vomero Premium, adidas Adios Pro / Evo SL) en Newsport, Dexter, moov, stockcenter y nike.com.ar, y guarda el historial para detectar descuentos de verdad.

Es un proyecto de uso personal y de baja frecuencia:
- como mucho un request cada pocos segundos por dominio, sin concurrencia contra el mismo sitio;
- respeta robots.txt;
- ante un bloqueo o un desafío, la corrida queda `blocked`. No se resuelven CAPTCHAs, no se rotan proxies y no se usan plugins stealth.

## Cómo corre

| Componente | Dónde |
|---|---|
| Newsport, Dexter, moov, stockcenter | GitHub Actions (`.github/workflows/tick.yml`, cada 15 min decide qué toca) |
| nike.com.ar | Solo en una Mac (LaunchAgent; necesita Chrome visible) |
| adidas.com.ar | Sin collector: un userscript lee la página que **vos** abrís a mano y la inserta en Supabase; el tick la procesa |
| Base de datos | Supabase Postgres (plan Free) |
| Alertas de ofertas y empujones de adidas | Telegram |
| Estado diario y problemas | Issues del repo (label `status`, `alerta`, `revisar`) + healthchecks.io |

Puesta en marcha paso a paso: [`docs/cloud-setup.md`](docs/cloud-setup.md).

## Captura asistida de adidas

adidas.com.ar no se scrapea: Akamai lo bloquea y robots.txt prohíbe la búsqueda y el stock. El precio entra cuando **vos** abrís un producto en tu Chrome. El userscript:
- lee lo que la página ya cargó;
- arma una whitelist de datos de producto (código, nombre, precios y talles; nada de tu cuenta, carrito ni wishlist);
- la inserta en la tabla `manual_captures` de tu Supabase.

**Nunca** hace requests a adidas.com.ar ni navega por su cuenta. El próximo tick (≤ 15 min) la procesa.

Antes de instalarlo, verificá los permisos de la Data API: [`docs/cloud-setup.md`, paso 8](docs/cloud-setup.md#8-captura-de-adidas-data-api-y-userscript).

Instalación en Chrome (macOS):
1. Instalá **Tampermonkey** desde la Chrome Web Store.
2. Habilitá los userscripts: `chrome://extensions` → Tampermonkey → *Detalles* → activá **"Permitir scripts de usuario"** (Chrome 138 o posterior). En versiones anteriores, activá el **Modo de desarrollador** arriba a la derecha de `chrome://extensions`. Sin esto, el script se instala pero no corre.
3. En esa misma pantalla, *Acceso al sitio* → "En sitios específicos" → `https://www.adidas.com.ar`.
4. Instalá el script: abrí [`userscripts/adidas-capture.user.js`](userscripts/adidas-capture.user.js) en GitHub → botón *Raw*, y Tampermonkey ofrece instalarlo. También podés ir a Tampermonkey → *Utilidades* → importar el archivo.
5. Configuralo una vez: ícono de Tampermonkey → **"running-deals: configurar"**. Pide:
   - la URL del proyecto (`https://<ref>.supabase.co`);
   - la publishable key (`sb_publishable_…`).

   Quedan guardadas en Tampermonkey, no en el archivo.
6. Abrí a mano un producto, por ejemplo un Adios Pro 4. Abajo a la derecha aparece **"✓ enviado (se procesa en la próxima corrida)"**.
7. A los 15 min: `uv run running-deals captures`. Muestra el estado, el precio y si tu talle tiene stock.

Problemas comunes:
- **No aparece el badge:** falta el permiso de scripts de usuario (paso 2) o el acceso al sitio (paso 3).
- **Tampermonkey pregunta por un dominio `supabase.co`:** elegí "Permitir siempre". Es el único destino del script.
- **"✗ falta configurar":** paso 5.
- **"✗ clave inválida":** revisá que sea la publishable de tu proyecto.
- **"✗ rechazado por la base":** formato inesperado o más de 60 capturas en la última hora.
- **"✗ página de bloqueo, no se envió":** Akamai te mostró su página de error. No se envía nada; probá más tarde.
- **"• ya enviado hace N min":** el mismo producto al mismo precio no se reenvía durante 10 min.
- **Otros colores:** cada captura guarda también los otros colores que muestra la página, con su precio. Si llegaste a un color eligiéndolo en "Colores", adidas no recarga la página y esos datos quedan viejos: se guarda tu color, pero no los otros. Para tenerlos, recargá (⌘R).

## Modelos, códigos y variantes

El match es siempre por código de artículo (`config/tracked.yaml`). El heartbeat diario avisa:
- **Códigos nuevos sin mapear:** `uv run running-deals map-code <CÓDIGO> --model "<modelo>"`.
- **Variantes nuevas detectadas** (Woven, Exo, ATR, SE…: salen de la búsqueda de un modelo pero
  caen en sus `exclude_terms`): quedan sin mapear con el modelo sugerido. Nunca se crean solas; si
  te interesa una, `uv run running-deals add-model "<nombre>" --codes X,Y --search-terms "..."`
  la agrega a `tracked.yaml` (conserva los comentarios) y vincula lo que ya está en la base.
  Después, commit y push del `tracked.yaml`.
- **Desvinculados por género:** si la captura de la página propia de adidas de un código mapeado
  dice "mujer", el código deja de estar vinculado a su modelo en todas las tiendas y no entra en
  alertas. Sacalo de `tracked.yaml`.

## Alertas de ofertas

Cada tick de la nube evalúa las reglas de `config/rules.yaml` solo sobre **mis talles con stock**:
- arranque en frío;
- mínimo de 90 días;
- mediana de 60 días ponderada por tiempo;
- contra el oficial;
- descuento por color.

Manda un mensaje por modelo, con el link de cada tienda y desde cuándo está ese precio. Si el mismo precio aparece en Dexter y Stock Center, va en una sola alerta. Una alerta no se repite salvo que el precio baje más.

- `uv run running-deals rules`: dry-run, qué saldría ahora (no escribe nada). `--all` muestra la tabla de cada talle que cumple.
- `uv run running-deals rules --send-test [--code FD8311-800]`: manda las ofertas de ahora con `[PRUEBA]` para ver el formato.
- **El envío real se activa** con la variable de repo `RD_ALERTS_ENABLED=true` (Settings → Secrets and variables → Actions → Variables). Hasta entonces, el tick guarda las alertas en la tabla `alerts` sin mandarlas.
- **Promos bancarias:** `config/bank_promos.yaml`. Cargá tus tarjetas en `my_cards` y las promos con vigencia. El precio con banco se muestra aparte.
- **Colores que no querés:** `exclude_colors` en el modelo de `tracked.yaml` (código o texto del color).
- **Empujones de adidas:** un mensaje con links para que abras la página y la captures. Sale solo para modelos con URL (de `adidas_url` en `tracked.yaml` o de una captura anterior) cuya captura venció o nunca se hizo. Como máximo uno por día, salvo en eventos. Los modelos sin URL aparecen en el issue de estado.

## Desarrollo

```bash
uv sync
uv run pytest                 # sin red, contra tests/fixtures/
uv run ruff check . && uv run ruff format --check . && uv run mypy
scripts/test_pg.sh up         # opcional: tests de storage también contra Postgres (docker)
uv run python scripts/build_userscript.py   # regenera el userscript después de tocar userscripts/src/
```

Más detalle:
- decisiones y estado: [`CLAUDE.md`](CLAUDE.md);
- discovery de cada tienda: [`docs/discovery.md`](docs/discovery.md);
- talles: [`docs/sizing.md`](docs/sizing.md).
