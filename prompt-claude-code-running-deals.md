# Proyecto: running-deals — detector de ofertas reales en zapatillas de running (Argentina)

## Contexto

Soy Senior Data Engineer (Python, AWS, Iceberg, Airflow). Quiero un proyecto personal que siga los precios de modelos puntuales de zapatillas de running en tiendas argentinas, guarde el historial y me avise por Telegram cuando aparezca una **oferta real**, es decir un precio bajo comparado con el historial y no un "precio original" tachado e inflado.

Trabajá por fases. **Al terminar cada fase corré los tests, resumí qué hiciste y qué decisiones tomaste, y frená para que yo revise antes de seguir.** Si algo de este documento choca con lo que encuentres en la realidad (por ejemplo, un endpoint que no existe), decímelo y proponé una alternativa. No inventes endpoints ni estructuras de respuesta: verificá todo contra los sitios reales.

## Modelos y talle (completar)

```yaml
# config/tracked.yaml (valores iniciales, los ajusto yo)
user:
  sizes:            # mi talle en distintos sistemas, porque cada tienda usa uno distinto
    us: "TODO"      # ej "9.5"
    ar: "TODO"      # ej "42"
    uk: "TODO"
models:
  - name: "Nike Alphafly 3"
    brand: nike
    search_terms: ["alphafly 3"]
    style_codes: []         # se completan en la Fase 0 (ej FD8311-xxx); hay varios colores
  - name: "adidas Adizero Adios Pro 4"
    brand: adidas
    search_terms: ["adios pro 4"]
    style_codes: []         # ej JP6623, IH9693
  # TODO: agregar otros Adizero (Boston, Evo SL, etc.)
```

## Tiendas

| Tienda | Rol | Lo que sé (verificar) |
|---|---|---|
| nike.com.ar | precio oficial de referencia | Lo opera Southbay (distribuidor), no Nike global. No sé en qué plataforma corre. |
| adidas.com.ar | precio oficial de referencia | URLs de producto tipo `/zapatillas-adizero-adios-pro-4/JP6623.html` (el código de artículo está en la URL). Tiene Akamai Bot Manager. |
| newsport.com.ar | revendedor | VTEX. Probar la API pública `/api/catalog_system/pub/products/search?ft=...` (trae `Price`, `ListPrice` y `AvailableQuantity` por SKU) y/o Intelligent Search. |
| dexter.com.ar | revendedor | Grupo Dabra, Salesforce Commerce Cloud. Probablemente sirva para moov.com.ar y stockcenter.com.ar con el mismo código. |
| Mercado Libre (tiendas oficiales de Nike y Dexter) | opcional, Fase 5 | API oficial; requiere app y token. |

## Reglas de scraping (no negociables)

- Uso personal y frecuencia baja: como máximo 1 request cada pocos segundos por dominio, con jitter. Nunca requests en paralelo al mismo dominio.
- Revisar robots.txt de cada sitio en la Fase 0 y contarme qué dice.
- **No** resolver CAPTCHAs, **no** usar servicios para saltar protecciones anti-bot, **no** rotar proxies. Si una tienda bloquea (403, challenge, página vacía), se registra la corrida como `blocked`, se saltea esa tienda y se sigue con las demás.
- Para sitios que necesiten JS, usar Playwright con un navegador normal. El proceso va a correr desde mi casa (IP residencial), no desde la nube.
- Preferir siempre JSON (API pública, XHR que usa el propio sitio, JSON-LD en el HTML) antes que parsear el DOM.

## Stack

- Python 3.12, gestionado con `uv`. `httpx` (async), `playwright`, `pydantic` v2, `typer` para la CLI, `structlog` para logs.
- Almacenamiento: SQLite al principio, detrás de una interfaz `Storage` (repositorio) para poder migrar después a Postgres o a S3 + Iceberg sin tocar los collectors.
- Payload crudo de cada respuesta guardado en `data/raw/{store}/{date}/...json.gz` (bronze), además de las tablas normalizadas (silver).
- Notificaciones: bot de Telegram (token y chat_id en `.env`, nunca commiteados; incluir `.env.example`).
- Tests: `pytest` con fixtures grabados (JSON/HTML reales guardados en `tests/fixtures/`). **Los tests no tocan la red.**
- Lint: `ruff` y `mypy` en modo estricto razonable.
- Ejecución: `Dockerfile` y `docker-compose.yml` para dejarlo corriendo en una máquina de mi casa.

## Modelo de datos

- `models`: id, name, brand, style_codes.
- `stores`: id, name, platform, base_url.
- `listings`: id, store_id, model_id, url, store_product_id, style_code, title, first_seen, last_seen.
- `price_snapshots` (solo inserts, nunca update): ts, listing_id, size_raw, size_us, list_price, sale_price, currency, in_stock, stock_qty (si existe), raw_ref (path del payload crudo).
- `runs`: id, store_id, started_at, finished_at, status (`ok` | `partial` | `blocked` | `error`), n_listings, n_snapshots, error.
- `bank_promos` (cargada a mano desde `config/bank_promos.yaml`): store, banco o tarjeta, día de la semana, % de descuento, tope de reintegro, cuotas sin interés, vigencia.
- `alerts`: id, ts, listing_id, size, rule, price, reference_price, sent.

**Matching:** la clave canónica entre tiendas es el código de artículo del fabricante (Nike `FD8311-101`, adidas `JP6623`). Normalizalo (mayúsculas, guion estándar) y extraelo de la URL, la referencia o el título con regex. Si un listing no tiene código, guardalo con `style_code = NULL` y reportalo para que yo lo mapee a mano en el config. **No** hacer matching difuso automático.

**Talles:** cada tienda usa un sistema distinto (AR, US, UK, cm). Armá una tabla de conversión por marca y normalizá a `size_us`. Si un talle no se puede convertir con certeza, guardá `size_raw` y dejá `size_us` en NULL.

## Interfaz de collectors

```python
class Collector(Protocol):
    store: str
    async def discover(self, model: TrackedModel) -> list[Listing]: ...    # buscar listings del modelo
    async def snapshot(self, listing: Listing) -> list[PriceSnapshot]: ... # precio y stock por talle
```

Cada collector es independiente: si uno falla, los demás siguen. Debe tener timeouts, reintentos con backoff (máximo 2) y detección explícita de bloqueo.

## Detección de ofertas (configurable en `config/rules.yaml`)

Las reglas se evalúan por listing y **por talle**, y solo cuentan los talles míos con stock:

1. **Mínimo histórico:** `sale_price` <= mínimo de los últimos 90 días (o percentil 10, configurable), con al menos N días de historia.
2. **Descuento contra la mediana:** el precio está X% (default 20%) por debajo de la mediana de los últimos 60 días del precio efectivo.
3. **Descuento inflado (flag, no alerta):** el `list_price` subió en los 14 días previos a que aparezca el descuento. Si pasa, la alerta tiene que decirlo.
4. **Contra el oficial:** precio de un revendedor vs. precio vigente del mismo código en nike.com.ar / adidas.com.ar.
5. **Precio efectivo con banco:** calcular también el precio aplicando la mejor promo bancaria vigente ese día (`bank_promos`) y mostrarlo en la alerta como dato aparte, sin mezclarlo con el precio de lista.

Antispam: no repetir la misma alerta (listing + talle + regla) si el precio no bajó más desde la última, con un cooldown configurable.

Formato de la alerta en Telegram: modelo, color/código, tienda, talle, precio, precio de referencia y % real, mínimo de 90 días, flag de descuento inflado, precio efectivo con banco y link.

## Scheduling adaptativo

- `config/schedule.yaml` con intervalo normal (default 3 h), ventanas de evento con intervalo corto (default 45 min) y chequeos extra a las 00:05 y 00:30.
- Eventos precargados (editables): Hot Sale (mayo), CyberMonday (principios de noviembre), Black Friday y una ventana de fin de temporada. Las fechas exactas van en el config, no hardcodeadas.
- Implementarlo como un proceso de larga duración (APScheduler o un loop simple) y, además, un comando `run-once` para cron o para debug.

## Análisis para calibrar la frecuencia

Comando `running-deals stats` que, a partir de `price_snapshots`, calcule por tienda:

- frecuencia observada de cambios de precio (cambios por día),
- duración mediana y mínima de un descuento (desde que baja hasta que vuelve),
- intervalo recomendado = mitad de la duración mínima observada de un descuento, con piso y techo configurables.

## Observabilidad

- Logs estructurados en JSON.
- Si una tienda acumula 3 corridas seguidas con `blocked`, `error` o 0 listings, mandar una alerta de salud por Telegram (probablemente cambió el sitio).
- `running-deals health` muestra el último estado de cada tienda.

## CLI

`init-db`, `discover`, `run-once [--store X]`, `serve` (scheduler), `stats`, `health`, `history --model "..." [--size 9.5]` (imprime una tabla con la evolución del precio).

## Fases

**Fase 0 — Discovery (sin escribir collectors todavía).** Para cada tienda, con Playwright, capturá los requests XHR/fetch al buscar y al abrir un producto de cada modelo. Documentá en `docs/discovery.md`: plataforma, endpoints útiles, parámetros, cómo vienen precio, precio de lista, stock y talles, dónde aparece el código de artículo, qué dice robots.txt y si hubo bloqueo. Guardá respuestas reales como fixtures. Completá los `style_codes` encontrados. **Frená y mostrame el informe.**

**Fase 1 — Esqueleto + Newsport.** Estructura del repo, config, storage SQLite, modelo de datos, collector VTEX con tests, `run-once` y `history`.

**Fase 2 — Nike, adidas y Dexter.** Un collector por tienda, según lo que se haya encontrado en la Fase 0. Para adidas, si queda bloqueado incluso con un navegador real a frecuencia baja, dejalo marcado como `blocked` y contámelo; no intentes saltar la protección.

**Fase 3 — Reglas de ofertas + Telegram + antispam + promos bancarias.** Tests de cada regla con series de precios sintéticas (incluido el caso de descuento inflado).

**Fase 4 — Scheduler adaptativo, health, stats, Docker, README** (cómo levantarlo, cómo agregar un modelo, cómo cargar promos bancarias).

**Fase 5 (opcional) — Mercado Libre** con la API oficial.

**Fuera de alcance por ahora:** UI web, deploy en AWS. Igual dejá la interfaz de storage y los collectors desacoplados para que más adelante pueda portarlo a Lambda + S3/Iceberg + Athena.

## Criterios de calidad

- Código tipado, funciones chicas y sin lógica de negocio dentro de los collectors (solo extraer y normalizar).
- Precios guardados como enteros en centavos (ARS), nunca floats.
- Timestamps en UTC en la base; mostrarlos en America/Argentina/Cordoba.
- Cada collector con al menos un test de parsing contra un fixture real y un test de detección de bloqueo.
- Mantené un `CLAUDE.md` en el repo con las convenciones y decisiones que vayamos tomando, para retomar en próximas sesiones.
