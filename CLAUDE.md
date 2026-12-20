# running-deals

Detector de ofertas reales de zapatillas de running en tiendas argentinas, **en mi talle**. La especificación vigente es `docs/prompts/v2.md`; `docs/prompts/v1.md` es la original, solo como histórico.

## Principio: el sistema funciona con la Mac apagada (2026-12-20)
- **El sistema funciona con la Mac apagada:** todo proceso de fondo corre en la nube (GitHub Actions + Supabase).
- **Nike tiene precisión reducida sin la Mac:** la señal sale de ML y de los revendedores. nike.com.ar se usa cuando está disponible.
- nike.com.ar (LaunchAgent, con el chequeo de batería) **sigue siendo la referencia principal de Nike y no se reemplaza**.
- La tienda oficial de Nike en ML (Fase 4) es **complementaria**, en la nube: sirve como señal de cambio y **nunca como precio de referencia**, porque puede tener sobreprecio.
- La captura de adidas no cuenta: no es un proceso de fondo, solo corre cuando yo navego.
- Nada nuevo puede depender de la Mac.

## Forma de trabajo
- Se trabaja **por fases**. Cada fase empieza en plan mode, con el plan aprobado antes de escribir código. Al terminar: tests + ruff + mypy, resumen y **frenar para revisión**.
- Commits chicos, uno por bloque lógico, con mensajes descriptivos.
- Respuestas, preguntas, docs y comentarios en **español**. Identificadores de código en inglés.
- No inventar endpoints ni estructuras: si algo no coincide con la realidad, avisar y proponer alternativa.

## Estado
- Fase 0 (discovery): hecha el 2026-12-15 → `docs/discovery.md`.
- Fase 1 (esqueleto + VTEX Newsport/Nike + talles): hecha el 2026-12-15. Talles de Nike **confirmados**: US 10.5 y 11.
- Fase 2 (SFCC: Dexter, moov, stockcenter): hecha el 2026-12-15.
- Fase 2.5 (cloud gratis: Supabase + GitHub Actions + heartbeat): hecha el 2026-12-16. Historial reescrito con `git filter-repo` (autor noreply, IP de fixtures, imagen de talles de Nike y tokens de los `.gz` fuera) antes del primer push. En producción: repo público, Supabase migrado (`rd_pipeline`, Data API cerrada), Telegram, primera corrida manual ok (4 tiendas cloud, sin bloqueos desde IPs de GitHub), `RD_CRON_ENABLED=true` y LaunchAgent de Nike instalado (primera corrida ok).
- Fase 3 (captura asistida de adidas con inserción directa en Supabase): hecha el 2026-12-17. Prueba de punta a punta ok: captura 3 (JP6623) `processed`, $499.999 y mi talle con stock. Incluye selectores sobre la PDP real, `color_name` en todas las tiendas y otros colores de la página, fixtures reales, variantes (`unmapped` con `suggested_new_model`, `add-model`), Evo SL Woven aparte, red de seguridad por género y `data-api-check`.
- **Orden cambiado: la Fase 5 va antes que la 4** (decidido el 2026-12-17). Siguiente: Fase 4, con prioridad en la tienda oficial de Nike en ML como señal complementaria en la nube, sin reemplazar nike.com.ar (decidido el 2026-12-20).
- En curso: Fase 5 (reglas + alertas por Telegram). Código hecho el 2026-12-17: `offers/` (motor, alertas, bancos, empujones), migración `0005` (reemplaza la tabla `alerts` vacía de la `0001`), `config/rules.yaml`, `config/bank_promos.yaml` (vacío; las promos las carga el usuario) y `adidas_url`/`exclude_colors` en `tracked.yaml`. **Envío real apagado** hasta que el usuario apruebe el formato (`rules --send-test`) y se cree la variable `RD_ALERTS_ENABLED=true`. Revisar umbrales a los 21 días de historia (2027-01-06). El 2026-12-20 se cerraron estos puntos:
  - formato final de la alerta;
  - las alertas guardadas con el envío apagado salen una vez al activarlo;
  - empujones solo para modelos con URL;
  - el bot queda solo para ofertas: el estado y los problemas pasan a issues, más healthchecks.io;
  - arreglo de Nike con la Mac dormida.

## Fases (v2)
1. Esqueleto + parser VTEX compartido + Newsport + Nike + módulo de talles. **Frenar para que confirme los talles de Nike.**
2. SFCC: Dexter, moov y stockcenter (antes, discovery corto de moov y stockcenter).
2.5. Cloud gratis: storage en Supabase (Postgres), scheduler en GitHub Actions, Nike local con LaunchAgent, bronze como artifacts y heartbeat diario por Telegram.
3. Captura asistida de adidas (userscript Tampermonkey → tabla `manual_captures` de Supabase; sin server local).
5. Reglas + Telegram (alertas) + antispam + promos bancarias + empujones. **Se hace antes que la 4.**
4. Mercado Libre: API oficial, solo tiendas oficiales (adidas, Nike, Dexter). La tienda oficial de Nike en ML es una señal complementaria y no una referencia: nike.com.ar sigue siendo la referencia de Nike.
6. *(Opcional)* stats, health avanzado, Docker. El scheduler y el heartbeat ya están en la 2.5.

## Comandos
- `uv run pytest`: tests, siempre sin red y contra `tests/fixtures/`.
- `uv run ruff check .`, `uv run ruff format .` y `uv run mypy` (estricto sobre `src/`).
- Tests contra Postgres también: `scripts/test_pg.sh up` (docker `postgres:17` con el bootstrap real) y exportar `RD_TEST_PG_URL`/`RD_TEST_PG_ADMIN_URL`. Sin esas variables, los tests de Postgres se saltean. CI los corre siempre.
- CLI: `uv run running-deals init-db | migrate | discover | run-once [--store X] [--force] [--where cloud|local] | tick [--where cloud] [--force-store X] [--heartbeat-now] [--status-file F] | heartbeat [--dry-run] [--force] | telegram-chat-id | telegram-test | captures [--status X] [--process] | data-api-check | history --model "..." [--size-us 10.5] | sizes | map-code CODE --model "..." | add-model "<nombre>" --codes X,Y --search-terms "a, b" [--exclude-terms ...] [--brand ...] | rules [--all] [--send-test [--code X]]`.
- `heartbeat [--dry-run] [--force]`: muestra o publica el estado diario (issue con `GITHUB_TOKEN`; Telegram solo con `RD_HEARTBEAT_TELEGRAM=true`).
- `rules`: dry-run de las reglas sobre la base (qué alertas y empujones saldrían ahora, sin escribir). `--send-test` manda a Telegram las ofertas de ahora con `[PRUEBA]`, sin antispam ni tabla.
- Base: Postgres (Supabase) si hay `SUPABASE_DB_URL` en `.env`; si no, `data/running_deals.sqlite` (`RD_DB`). `RD_STORAGE=postgres|sqlite` lo fuerza. Bronze: `data/raw/{store}/{fecha}/` (en Actions, artifact de 7 días). Debug: `data/debug/` (artifact de 30 días).
- `python3 scripts/scrub_fixtures.py`: limpia tokens de sesión e IPs de fixtures nuevos (un test falla si falta). El repo es **público**.
- `uv run python scripts/trim_adidas_fixture.py <página.html> <nombre>`: recorta una PDP de adidas guardada a mano (`copy(document.documentElement.outerHTML)`) a `tests/fixtures/adidas_manual/<nombre>.html.gz`. El crudo (`product_*.html`) está en `.gitignore`.
- `uv run python scripts/discovery.py ...`: herramienta para volver a hacer discovery cuando cambia un sitio. Ver `docs/discovery-tool.md`. **No se borra.**

## Reglas de scraping (no negociables)
- 1 request cada pocos segundos por dominio, con jitter. Nunca concurrencia contra el mismo dominio.
- Respetar robots.txt (ver `docs/discovery.md`): en Dabra está prohibido `/on/demandware.store`; en adidas, `/search?*` y `/api/products/*/availability`.
- No resolver CAPTCHAs, no usar servicios anti-bot, no rotar proxies, **no usar plugins stealth ni falsear fingerprint o user agent**.
- Detectar bloqueos **por contenido y no solo por status**: Akamai devuelve 200 con la página de error. Un bloqueo o desafío marca la corrida como `blocked` y se sigue con otra tienda.
- **Qué corre dónde** (`runs_in` en `stores.yaml`): Newsport y Dabra en `cloud` (GitHub Actions) y también `local`; **Nike solo `local`** (Chrome visible + IP residencial). Con `GITHUB_ACTIONS=true`, una tienda sin `cloud` no corre ni pidiéndola. **Nunca** se intenta Nike desde GitHub ni se buscan formas de pasar Cloudflare. Si una tienda queda `blocked` desde la nube, pasa a `local`: no hay evasión.

## Decisiones por tienda
- **Newsport:** VTEX, httpx directo a `/api/catalog_system/pub/products/search`.
- **Nike (nike.com.ar):** VTEX detrás de Cloudflare. Playwright con Chrome normal abre la página y hace `fetch()` a la misma API VTEX. Parser VTEX compartido con Newsport. Condiciones:
  - verificar y documentar que robots.txt no prohíbe los paths de API usados (si los prohíbe, frenar y avisar);
  - **una sola sesión de navegador por corrida**, reutilizada para todas las búsquedas;
  - cualquier desafío de Cloudflare ("verify you are human", captcha, interstitial) → `blocked`, sin intentar resolverlo.
  - **Frecuencia: `min_interval_hours: 6`** en `config/stores.yaml` (el modo visible abre una ventana en la Mac; conservador con Cloudflare). Una corrida `blocked` también cuenta. En ventanas de evento manda el intervalo de evento. `run-once --force` lo saltea a mano. **Si Cloudflare desafía también en modo visible: se acepta el `blocked`, no se busca otra forma de entrar.**
  - **Headless queda bloqueado (403 de Cloudflare en la home); hace falta Chrome visible** (`headless: false` en `config/stores.yaml`). Por eso Nike corre solo en la Mac (LaunchAgent, sesión gráfica).
  - La búsqueda `ft=` de VTEX con varias palabras pierde resultados en nike.com.ar: usar términos de una palabra (`alphafly`, `vaporfly`).
- **adidas.com.ar:** **sin collector automático.** Precio de referencia, en orden de prioridad:
  1. `manual_capture`: un userscript de Tampermonkey (`userscripts/`) lee la página que **yo** abrí a mano (nunca hace requests a adidas ni navega) y la inserta directo en la tabla `manual_captures` de Supabase vía la Data API, con la publishable key guardada en `GM_setValue` (header `apikey`; nunca en el repo). **Sin capture-server.** El siguiente tick cloud procesa las filas (`capture/process.py`): parseo en Python, dedup URL+precio en 10 min, snapshots `manual_capture` en `adidas_manual` y estado `processed`/`duplicate`/`rejected`/`error`. Vale durante `manual_capture_ttl_days` (default 7).
     - **Privacidad (navego logueado):** el payload es una whitelist de datos de producto armada en el navegador (JSON-LD solo `Product`/`Offer` con claves permitidas; DOM solo precios y talles; del blob embebido, solo campos de producto). Python la valida otra vez con `extra="forbid"` y rechaza cualquier cosa con forma de email o claves de usuario/carrito/wishlist: en ese caso borra el payload y no guarda nada en bronze ni en debug. El raw de bronze es el payload ya filtrado.
     - `anon` solo tiene `INSERT` de 4 columnas en `manual_captures` (RLS con una política, constraints de URL/código/tamaño, tope de 60/hora con un trigger `SECURITY DEFINER`). `data-api-check` lo verifica contra el Supabase real.
     - El parseo es la única fuente de verdad; `extract.js` solo extrae. Talles por match de etiqueta (`43 (UK 10)`: AR y UK tienen que coincidir); sin talles visibles → `size_raw="*"` (no entra en alertas) y no se marca nada sin stock.
     - **Navegación sin recargar** (elegir otro color): el blob `__NEXT_DATA__` queda del primer producto. Se usa solo si su `id` coincide con el de la URL, y el DOM solo si el color marcado en "Colores" es el de la URL.
     - **Otros colores:** la página trae los otros colores del modelo en el blob (`product_link_list`: código, color y precios, sin talles). Cada uno se guarda como su propio listing con un snapshot `*`, sin pedir nada más. El `*` nunca se marca sin stock. En `reference_prices`, la lista de adidas sale del último snapshot del listing, no del máximo entre talles.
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
  - **Nike en ML (decidido el 2026-12-20):** es una fuente complementaria en la nube y una señal de cambio. **Nunca es el precio de referencia**, porque puede tener sobreprecio frente a nike.com.ar. El discovery compara, por código y talle, la diferencia en % (sobreprecio o descuento) y si los precios cambian juntos.
  - **Alertas de Nike en ML:**
    - Si la baja la detecta solo ML (sin snapshot reciente de nike.com.ar), la alerta dice "posible oferta en Nike, verificar en nike.com.ar", con el link a nike.com.ar y el precio de ML aparte.
    - Si hay snapshot reciente de nike.com.ar, manda su precio.

## Cloud (Fase 2.5)
- **Supabase Free (500 MB):** el pipeline se conecta con el rol propio **`rd_pipeline`** (sin superuser ni bypassrls), creado una vez con `migrations/bootstrap_supabase.sql`. Se conecta por el **Session pooler** (IPv4, 5432; usuario `rd_pipeline.<project-ref>`): GitHub Actions es solo IPv4. Sin prepared statements.
- **Migraciones** versionadas en `migrations/postgres/NNNN_*.sql` (`schema_migrations`). **Solo las aplica el tick de GitHub** (`migrate` se niega fuera de Actions). Las corridas locales (`init_schema` en Postgres) nunca migran: si hay pendientes o desconocidas, frenan con `PendingMigrationsError`. Una migración ya aplicada en Supabase no se edita: se corrige con otra (ver `0004`, que completó la `0002` que el LaunchAgent había aplicado a medias desde el checkout de trabajo). `migrate` rechaza correr como `postgres`/superusuario y cierra la Data API en cada corrida (RLS en todo y nada para `anon`/`authenticated`, salvo `DATA_API_TABLES`). SQLite (`schema.sql`) mantiene la misma estructura: un test compara las columnas.
- **Snapshots solo con cambios:** se inserta si cambia precio de venta o lista, stock sí/no, seller, `size_us` o `promo_tags` (JSON con claves ordenadas). `stock_qty` a solas no cuenta. Un talle que desaparece → `in_stock=false`. `observations` registra cada listing mirado en cada corrida.
- **Disparo del tick:** el principal es **pg_cron de Supabase** → `workflow_dispatch` (`ops/supabase/tick_trigger.sql`, corrido a mano como `postgres`; token fine-grained solo con *Actions: RW* en Vault; job diario de limpieza de `cron.job_run_details`). El cron de GitHub de `tick.yml` es el respaldo: no disparó casi nunca. Cada tick cloud se anota en kv `cloud_ticks`. El heartbeat muestra la cantidad y el mayor hueco (⚠️ > 45 min, con pista) y avisa 14 días antes de `ops.github_token_expires` (`schedule.yaml`).
- **GitHub Actions** (`tick.yml`): cron cada 15 min (respaldo), que solo corre si la variable `RD_CRON_ENABLED == 'true'`, más `workflow_dispatch`; concurrency `pipeline`. El tick decide con `config/schedule.yaml` + la tabla `runs`. Acciones fijadas por SHA (dependabot semanal). Inputs por env, nunca interpolados en `run:`. Cuando el tick hizo algo, `status/last_run.json` va a la rama `status` (mantiene vivo el cron, que se apaga tras 60 días sin actividad).
- **Bronze:** el crudo nunca entra a la base. `raw_ref = file:…#sha256:…` local o `gha:<run_id>/…#sha256:…` en Actions.
- **El bot de Telegram queda solo para ofertas y empujones** (cosas accionables). Lo operativo va a issues del repo (`ops.py`, `notify/github.py`, con el `GITHUB_TOKEN` del workflow y `issues: write`):
  - **Estado diario:** un issue fijo, "Estado de running-deals" (label `status`, pinned). Desde las 21:00 Córdoba, una vez por día, el tick reescribe el cuerpo con el texto del heartbeat:
    - corridas de 24 h por tienda;
    - Nike sin corrida ok > 24 h;
    - capturas;
    - ticks y token;
    - tamaño de la base;
    - adidas sin URL.

    Abajo va el historial de 30 días colapsado (kv `status_history`). Solo se edita, nunca se comenta.
  - **Problemas por excepción:** `health.detect` corre en cada tick y mira:
    - Nike sin corrida ok > 24 h;
    - 3 corridas seguidas blocked/error/abandoned/0 listings;
    - hueco de ticks > 45 min en las últimas 3 h;
    - token a 14 días de vencer;
    - base > 80 %;
    - capturas pendientes > 1 h.

    Abre un issue por tipo, con label `alerta` y título estable. Si ya hay uno abierto, actualiza el cuerpo; cuando la condición se resuelve, comenta "Resuelto" y lo cierra.
  - **Revisar:** "[revisar] códigos y variantes nuevas" (label `revisar`), con lo de 30 días; se cierra cuando no queda nada.
  - **Heartbeat por Telegram:** apagado salvo `RD_HEARTBEAT_TELEGRAM=true`. Los errores de Telegram y de GitHub nunca muestran tokens.
- **Dead man's switch:** cada tick de la nube que termina bien hace un GET a `HEALTHCHECKS_PING_URL` (secret; sin él, se saltea). El check de healthchecks.io (15 min, gracia 45 min, aviso por mail) lo configura el usuario: `docs/cloud-setup.md` §9.
- **Nike local:** LaunchAgent (`scripts/install_launchagent.sh`) cada 30 min, que respeta `min_interval_hours`; solo con sesión gráfica.
  - **Solo enchufada:** `run-nike.sh` corre solo con "AC Power" (`pmset -g batt`), o en batería si la Mac está en uso (`UserIsActive 1`: pantalla encendida, no DarkWake). En batería y en reposo sale con "saltado: en batería".
  - **Mac dormida (causa de las corridas "sin terminar" del 18 al 20/12):** launchd disparaba en un DarkWake, la Mac volvía a dormir en el medio, Supabase cortaba la conexión y `finish_run` no podía escribir.
  - **Arreglo:**
    - `run-nike.sh` corre bajo `caffeinate -i -s`;
    - tope duro `max_run_minutes: 10` (cancela, cierra Chrome y marca `error`);
    - keepalives en la conexión de Postgres;
    - `finish_run` reconecta y reintenta una vez;
    - al arrancar una corrida, las que llevan más de 1 h sin terminar quedan `abandoned` (migración `0006`). **Nunca corre el checkout de trabajo:** `~/.running-deals/bin/run-nike.sh` pone el clon `~/.running-deals/prod` en `origin/main` (fetch + reset --hard) y corre solo si el CI de ese commit está en verde (`gh`). Lee `~/.running-deals/.env` (`RD_ENV_FILE`; solo `SUPABASE_DB_URL`, modo 600). Ver `docs/cloud-setup.md` §7.
- **Capturas de adidas:** cada tick cloud procesa `manual_captures` antes de las tiendas (`claim` con `FOR UPDATE SKIP LOCKED`; un `captures --process` local no choca con el tick). El payload procesado se borra de la base (queda en bronze); el de `error`/`rejected` válido se conserva 30 días para debug. `reference_prices` toma la antigüedad de `observations`.

## Arquitectura
- `src/running_deals/`: `offers/` (Fase 5: `engine`, `alerts`, `bank`, `nudges`, `run`), `config` (pydantic), `env` (.env), `scheduler` + `tick`, `heartbeat`, `notify/telegram`, `domain`, `codes`, `money`, `sizing`, `http/` (limitador por dominio, robots.txt con comodines, detección de bloqueo y transportes httpx/Playwright con `get_json`/`get_text`), `collectors/` (`common.py` con la clasificación compartida, `vtex.py` y `sfcc.py`), `storage/` (Protocol `Storage`; `sql.py` común + `sqlite.py`/`postgres.py`; `factory.py` elige el motor; bronze `.json.gz`/`.html.gz` con hash), `capture/` (payload con whitelist, parse, process y `data_api`), `runner.py` (collector según `platform`) y `cli.py`. `userscripts/src/` (header, `extract.js`, `main.js`) → `scripts/build_userscript.py` genera `userscripts/adidas-capture.user.js` (commiteado; un test verifica que esté al día).
- Los collectors solo extraen y normalizan. La clasificación por código produce `mapped`, `unmapped` (con snapshots y `suggested_model`) o descartado (mujer, otra marca o el título no contiene el término).
- **Variantes (`exclude_terms`):** un producto que sale de la búsqueda de un modelo pero cae en sus `exclude_terms` (Woven, Exo, ATR, SE…) **no se descarta en silencio**: queda `unmapped` con `suggested_model` si otro modelo trackeado lo cubre, o con `suggested_new_model` (ej. "adidas Adizero Evo SL Woven") si no. El heartbeat las lista en "Variantes nuevas detectadas" (agrupadas, con cantidad de colores y precio de lista). **Los modelos no se crean solos:** se suman con `add-model` (ruamel, conserva comentarios; vincula los listings existentes). La captura de adidas usa la misma lógica (`covering_model`/`excluded_variant`).
- **Red de seguridad por género:** si la captura de la página propia de adidas de un código de `tracked.yaml` dice mujer (`W`), el código va a `unlinked_codes` y sus listings de **todas** las tiendas quedan `unmapped` con `unmapped_reason = 'género mujer'` (no participan en alertas; `upsert_listing` y `sync_models` respetan la tabla aunque el código siga en `tracked.yaml`). El heartbeat lo avisa como advertencia. Una captura posterior que diga hombre/unisex lo vuelve a vincular.
- **Códigos a revisar (`review_codes` en `tracked.yaml`, solo adidas):** quedan mapeados hasta que una captura de su página propia diga otro modelo (o una variante excluida). En ese caso se desvinculan en todas las tiendas (`unlinked_codes`, motivo "captura dice <modelo>"). El issue [revisar] los lista como pendiente, confirmado (sacalo de `review_codes`) o desvinculado. Ejemplo: HQ3301 ("Evo SL All Terrain" en Newsport) → Evo SL ATR.
- `sync_models` también desvincula los listings cuyo código ya no está en ningún modelo, y mueve los que pasaron a otro.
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
- adidas: Adios Pro 4, Adios Pro 5, Evo SL, Evo SL Woven (otro upper; separado para no mezclar precios de lista en la regla de descuento por color), Evo SL 2, Evo SL ATR. **Boston 13 no.**
- El match es **siempre por código de artículo, nunca por nombre** (cuidado con Evo SL / SL 2 / SL ATR y Vomero Premium / Plus / 18). Un listing sin código queda sin asignar y se reporta. Si un modelo no existe en ninguna tienda argentina, avisar y dejarlo comentado.

## Reglas de ofertas (`config/rules.yaml`, Fase 5)
- Se evalúan en **cada tick cloud** (`offers/run.py`, después de las tiendas) sobre todos los datos, Nike incluido. Solo **mis talles objetivo con stock** (`sizes_for`: Nike US 10.5/11, adidas 10.5), con el último precio de cada listing + talle. Un listing no visto en `stale_hours` (36 h) no se evalúa.
- Reglas (`offers/engine.py`):
  - arranque en frío (< 21 días de historia del listing + talle): ≥ 30 % sobre la lista, con la lista ±5 % de la referencia oficial o de otra tienda para el mismo código. En una tienda oficial la lista ya es la referencia;
  - mínimo de 90 días: nuevo mínimo estricto, con ≥ 21 días de cobertura;
  - mediana de 60 días **ponderada por tiempo** (cada precio pesa lo que duró, porque los snapshots son cambios): ≥ 20 % abajo, con ≥ 14 días de cobertura. Sin cobertura no dispara: el dry-run del 17/12 mostró falsos positivos con 1 día de datos;
  - contra el oficial: revendedor ≥ 20 % abajo de `reference_prices` (Nike vale 7 días; la captura de adidas, `manual_capture_ttl_days`);
  - descuento por color: ≥ 15 % abajo de la mediana de lista de los otros colores del modelo, en la misma tienda o en las oficiales.
- Flags informativos, que no disparan solos: descuento inflado (la lista subió en los 14 días previos) y cambio de generación (Pro 4 → Pro 5, Evo SL → Evo SL 2: baja desde que apareció el sucesor).
- `exclude_colors` por modelo en `tracked.yaml`: por código o por texto del color.
- **Alertas** (tabla `alerts`, `offers/alerts.py`):
  - **Sinónimos en títulos** (`TITLE_ALIASES`): "all terrain" → "atr" (Newsport publica el Evo SL ATR como "All Terrain", HQ3301).
  - **Clave de antispam:** modelo + talle + código, al precio más bajo entre tiendas. Las tiendas con ese precio van juntas, así que Dexter / Stock Center salen en una sola alerta.
  - **Antispam:** la misma clave no se repite salvo que baje ≥ 3 %. Se cierra cuando su talle se ve fresco y ya no cumple; si no hay datos frescos (Nike no corrió), queda abierta. Después de cerrar hay 72 h de cooldown.
  - **Mensaje:** uno por modelo, con "Modelo · US 10.5 / 11 · desde $X en <color> (<tienda>)". Los talles se juntan si coinciden código, precio y tiendas. Cada tienda lleva su link y "a este precio desde el dd/mm" ("(primer dato)" si es el primer snapshot). Suma reglas, referencia con fuente y antigüedad (salvo en la tienda oficial), mínimo de 90 días y flags.
- **Formato** (aprobado el 20/12):
  - primera línea: "🏷️ Modelo · US 10.5 / 11 · $X (-35%) en <primera parte del color> · <tiendas>";
  - por código: color completo, precio con lista y %, y "Por qué:" en lenguaje simple (los nombres técnicos de las reglas quedan en `alerts.rules`);
  - "Oficial:" con fuente y antigüedad, solo en revendedores;
  - "Mín. 90 d: $X" si hay 90 días de historia (si no, "Mín. desde dd/mm: $X"), seguido de "a este precio desde el dd/mm";
  - el link al final, una línea por tienda.
- **Envío:** solo con `RD_ALERTS_ENABLED=true` (variable de repo, pasa por `tick.yml`). Apagado, el tick guarda las alertas con `sent_at` NULL. Al activarlo, las abiertas que nunca salieron se mandan **una vez**. Un error de Telegram también deja `sent_at` NULL y se reintenta en el próximo tick.
- **Promos bancarias** (`config/bank_promos.yaml`, carga manual): solo las de tarjetas en `my_cards`, vigentes ese día (fecha y día de semana en Córdoba), con tope. El precio efectivo va **aparte** (💳) y nunca entra en las reglas. La tabla `bank_promos` de la `0001` no se usa.
- **Empujones de adidas** (`offers/nudges.py`): solo links. El link sale de `adidas_url` o, si no hay, de la URL de la última captura del modelo, que queda guardada sola en la base (`capture_urls`).
  - **Solo para modelos con URL y sin captura vigente:** nunca capturado (si se vende en alguna tienda), captura vencida, o en un evento sin captura desde que empezó. Si un revendedor lo tiene ≥ 15 % abajo, se aclara.
  - **Modelos sin URL:** nunca capturados y sin URL van al issue de estado, no a Telegram.
  - **Frecuencia:** uno por día desde las 09:00, y en eventos cada 6 h. Detrás de la misma variable.

## Convenciones de datos
- Precios en **centavos enteros** (VTEX manda floats en pesos: convertir con `Decimal`). UTC en la base; se muestran en `America/Argentina/Cordoba`.
- Códigos canónicos: Nike `AA0000-000`, adidas `AA0000`, en mayúsculas. Dabra antepone un prefijo de marca (`AD`, `NI`) que se quita. Newsport manda los de Nike sin guion.
- **Cada color es otro código de artículo** (otro listing). `listings.color_name` guarda el nombre que publica la tienda, solo informativo: ver la tabla de `docs/discovery.md`.
- Payload crudo en `data/raw/{store}/{date}/*.json.gz` (bronze) y tablas normalizadas (silver) detrás de la interfaz `Storage`.
