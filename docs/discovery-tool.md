# Herramienta de discovery (`scripts/discovery.py`)

Sirve para volver a relevar una tienda cuando cambia el sitio: un collector empieza a devolver 0 listings, cambia un campo, aparece un bloqueo nuevo o se suma una tienda. **No es un collector** y no se usa en producción.

## Qué hace

Abre el **Google Chrome local** (`channel="chrome"`) en modo **visible**, con un **perfil temporal limpio**, y hace este recorrido de forma secuencial:

1. `robots.txt` del dominio, leído con el navegador.
2. La home.
3. La búsqueda del término, si la tienda tiene una ruta de búsqueda permitida.
4. Hasta `--max-products` páginas de producto cuya URL contenga el término en forma de slug (`alphafly-3`).

En cada página guarda:
- todas las respuestas XHR/fetch o JSON (cuerpo + índice con URL, método, status y content-type),
- el HTML completo y los bloques JSON-LD,
- un `report.json` con título, status, marcadores de bloqueo y pistas de plataforma (VTEX/SFCC).

**Reglas que respeta:** entre acciones hay 3 a 6 s de jitter y nunca hace requests en paralelo. Si detecta un bloqueo (403/429 o marcadores de Cloudflare/Akamai en el contenido, aunque el status sea 200), **corta esa tienda**: no reintenta ni intenta resolver nada. No usa plugins stealth ni falsea el user agent.

## Uso

```bash
# Recorrido completo: robots + home + búsqueda + 2 productos
uv run python scripts/discovery.py --store newsport --term "alphafly 3"

# Llamar a una API desde el contexto de la página (p. ej. VTEX en Nike, detrás de Cloudflare)
uv run python scripts/discovery.py --store nike --term "alphafly 3" --skip-search \
  --fetch "/api/catalog_system/pub/products/search?ft=alphafly&_from=0&_to=49"

# Abrir una o más URL directas (salta robots/home/búsqueda)
uv run python scripts/discovery.py --store dexter --term "x" \
  --visit "/zapatillas-adidas-adizero-adios-pro-4-hombre/ADKI4780.html"
```

| Opción | Descripción |
|---|---|
| `--store` | `nike`, `newsport`, `dexter`, `moov`, `stockcenter`, `adidas` (adidas no tiene búsqueda: robots.txt prohíbe `/search?*`) |
| `--term` | Término de búsqueda. También se usa para elegir links de producto y para nombrar la carpeta de salida |
| `--max-products N` | Productos a abrir después de la búsqueda (default 2) |
| `--fetch PATH` | Repetible. Hace `fetch()` del path desde la página, después de la home. **Antes, comprobá que robots.txt lo permite** |
| `--visit PATH` | Repetible. Abre esas rutas directo y saltea el resto del recorrido |
| `--skip-search` | No buscar (útil con `--fetch`) |

## Salida

`discovery-out/{store}/{timestamp}_{term}/` (ignorado por git):

```
report.json         resumen: páginas, status, bloqueos, links, fetched
index.json          índice de XHR capturados
xhr/NNN_*.json      cuerpos de los XHR
{label}.html        HTML de robots/home/search/product_N/visit_N
{label}.jsonld.json bloques JSON-LD de cada página
fetch_NN.json       respuestas de --fetch
```

## Después de un discovery

1. Compará los campos nuevos con lo que documenta `docs/discovery.md` y actualizalo.
2. Copiá a `tests/fixtures/{store}/` las respuestas representativas. Recortá las listas grandes a pocos productos y comprimí con gzip los HTML grandes (`.html.gz`).
3. Corré `uv run pytest`. Si cambió la estructura, ajustá primero el parser y su test.
4. Si apareció un bloqueo, guardá también la página de bloqueo como fixture para el test de detección.

## Agregar una tienda

Sumá una entrada en `STORES`, al principio del script, con `base` y `search`. Ejemplos: VTEX `/{slug}?_q={q}&map=ft`, SFCC/Dabra `/buscar?q={q}`, y `""` si no hay búsqueda permitida.
