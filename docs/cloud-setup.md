# Puesta en marcha en la nube (costo $0)

Arquitectura:

| Qué | Dónde | Cómo |
|---|---|---|
| Newsport, Dexter, moov, stockcenter | **GitHub Actions** (repo público: minutos gratis) | `tick.yml` cada 15 min → `running-deals tick --where cloud` |
| Nike (nike.com.ar) | **Tu Mac** (Chrome visible + IP residencial) | LaunchAgent → `run-once --store nike --where local` (como mucho cada 6 h) |
| Base de datos | **Supabase** Postgres (plan Free, 500 MB) | rol propio `rd_pipeline` vía Session pooler |
| Crudo de las respuestas (bronze) | Artifacts del workflow | 7 días (30 si falló el parseo). En la base solo va `raw_ref` + hash |
| Aviso de que todo anda | Telegram | Resumen diario a las 21:00 (Córdoba). **Si no llega, algo se cayó.** |

Los secretos viven solo en `.env` (tu Mac, nunca se commitea) y en GitHub Secrets.

---

## 1. GitHub: repo público

1. **Email privado.** En GitHub: *Settings → Emails* → activá **"Keep my email addresses private"** y copiá la dirección `ID+usuario@users.noreply.github.com`. **Pasámela**: antes del primer push reescribo el autor de los commits con ese email, y de paso limpio del historial la IP y la imagen de Nike que encontró la auditoría.
2. Creá un repo **público** y **vacío**, sin README, licencia ni .gitignore: *New repository* → `running-deals` → Public.
3. Después de la reescritura, desde la carpeta del proyecto:
   ```bash
   git remote add origin git@github.com:<usuario>/running-deals.git   # o la URL https
   git push -u origin main
   ```
4. En *Actions* deberían aparecer `ci` (corre solo con el push) y `tick`. `tick` todavía no hace nada programado (ver paso 6).

## 2. Supabase: proyecto y rol `rd_pipeline`

1. En <https://supabase.com> → *New project*:
   - **Region:** `South America (São Paulo)` (`sa-east-1`).
   - **Database password:** generá una fuerte y guardala en tu gestor de contraseñas. Es la de `postgres`, que el pipeline **no** usa.
   - Si aparece la casilla **"Automatically expose new tables"** (Data API), **desmarcala**. Igual, `running-deals migrate` cierra la Data API por su cuenta: activa RLS en todas las tablas y no da ningún privilegio a `anon`/`authenticated`.
2. **Contraseña para `rd_pipeline`** (en tu Mac):
   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
   Solo usa letras, números, `-` y `_`, así que no hace falta URL-encoding.
3. **Crear el rol** (una sola vez): *SQL Editor* → *New query* → pegá el contenido de [`migrations/bootstrap_supabase.sql`](../migrations/bootstrap_supabase.sql), reemplazá `CAMBIAR_ESTA_CONTRASEÑA` por la del paso 2 → *Run*. No guardes la query con la contraseña.
4. **Armar `SUPABASE_DB_URL`:** botón *Connect* (arriba) → **Session pooler**. Te muestra algo así:
   ```
   postgresql://postgres.abcdefghijklmnop:[YOUR-PASSWORD]@aws-0-sa-east-1.pooler.supabase.com:5432/postgres
   ```
   Cambiá el usuario `postgres.<ref>` por **`rd_pipeline.<ref>`** (el `.<ref>` es obligatorio en el pooler compartido; sin él da "Tenant or user not found") y poné la contraseña de `rd_pipeline`:
   ```
   postgresql://rd_pipeline.abcdefghijklmnop:<contraseña-rd_pipeline>@aws-0-sa-east-1.pooler.supabase.com:5432/postgres
   ```
   - Usá el **Session pooler (5432)**: GitHub Actions es solo IPv4, y la conexión directa del plan Free es IPv6.
   - No uses el *Transaction pooler* (6543).
5. Guardala en `.env` (copiá `.env.example` si no lo tenés): `cp -n .env.example .env` y completá `SUPABASE_DB_URL`.
   **Las migraciones las aplica solo el tick de GitHub** (paso `Migraciones` de `tick.yml`, después de cada push a `main`). Desde la Mac, `migrate` se niega, y cualquier otra corrida local (LaunchAgent, `map-code`, `add-model`, `run-once`) frena con un error si la base tiene migraciones pendientes o que el código no conoce. La primera migración sale del primer tick manual (paso 6). Si el tick dice que estás conectado como `postgres`, el usuario del URI está mal.
6. **Verificá:**
   - *Table Editor*: aparecen las tablas, todas con RLS activado y sin políticas.
   - *Database → Roles*: `rd_pipeline` no es superusuario.

## 3. Telegram: bot y chat_id

1. En Telegram, abrí **@BotFather** → `/newbot` → poné un nombre y un usuario (tiene que terminar en `bot`). Te da un **token** `123456:ABC…`.
2. Ponelo en `.env` como `TELEGRAM_BOT_TOKEN=…`.
3. Abrí el chat con tu bot y mandale cualquier mensaje (por ejemplo, "hola").
4. Obtené tu chat_id:
   ```bash
   uv run running-deals telegram-chat-id
   ```
   Copiá la línea `TELEGRAM_CHAT_ID=…` a `.env`.
5. Probá: `uv run running-deals telegram-test` → te llega "running-deals: prueba de Telegram ✓".

## 4. GitHub Secrets

En el repo: *Settings → Secrets and variables → Actions → New repository secret*, uno por cada uno:

| Secret | Valor |
|---|---|
| `SUPABASE_DB_URL` | el URI del paso 2.4 (con `rd_pipeline.<ref>`) |
| `TELEGRAM_BOT_TOKEN` | el token de BotFather |
| `TELEGRAM_CHAT_ID` | tu chat_id |
| `HEALTHCHECKS_PING_URL` | *(opcional)* la URL de ping de healthchecks.io (§9) |

El bot de Telegram queda **solo para ofertas y empujones de adidas**. El estado diario y los problemas van a issues del repo (§10), con el `GITHUB_TOKEN` del workflow: no hace falta otro token.

Variables de repo (*Variables*, no *Secrets*):
- `RD_CRON_ENABLED=true`: activa el cron de respaldo (§6).
- `RD_ALERTS_ENABLED=true`: manda las alertas de ofertas. Sin ella, el tick las guarda en `alerts` sin mandarlas; al activarla, las abiertas que nunca salieron se mandan una vez.
- `RD_HEARTBEAT_TELEGRAM=true`: *(opcional, apagado por defecto)* manda además el resumen diario por Telegram.

## 5. Primera corrida manual (antes de activar el cron)

*Actions → tick → Run workflow* → marcá **heartbeat_now** → *Run workflow*.

Revisá:
- [ ] El job termina en verde. En el resumen del job está la tabla de corridas: las 4 tiendas cloud `ok` (es la primera vez, así que corren todas).
- [ ] Hay un **artifact** `raw-<id>` (crudo de las respuestas, 7 días).
- [ ] Existe la rama **`status`** con `status/last_run.json`.
- [ ] En Supabase (*Table Editor*), hay filas en `runs`, `listings`, `price_snapshots` y `observations`.
- [ ] Te llegó el **resumen por Telegram**.

**Si alguna tienda queda `blocked` desde GitHub** (las IPs de Azure son de datacenter): no se intenta ninguna forma de pasar el bloqueo. Avisame y la pasamos a `runs_in: [local]` (corre desde la Mac con el LaunchAgent).

## 6. Activar el cron

*Settings → Secrets and variables → Actions → **Variables*** → *New repository variable* → `RD_CRON_ENABLED` = `true`.

Desde ahí, `tick` corre cada 15 min:
- casi siempre no hay nada vencido y termina en segundos;
- cada 3 h corre las tiendas cloud (45 min en ventanas de evento, ver `config/schedule.yaml`);
- a las 21:00 manda el resumen.

Para pausar el cron de GitHub, cambiá la variable a `false`. Para pausar también el disparador de pg_cron, ver §6b.

### 6b. Disparador principal: pg_cron de Supabase

El cron de GitHub es "best effort": en este repo dejó de dispararse (2026-12-16, un solo evento `schedule` en ~10 h). El disparador principal es un job de **pg_cron** en Supabase, que llama a `workflow_dispatch` de `tick.yml` a los :03/:18/:33/:48. El cron de GitHub queda de respaldo: el tick es idempotente, y `concurrency: pipeline` encola los disparos que coincidan.

1. **Token** (nunca lo pegues en el chat, en el repo ni en `.env`): GitHub → *Settings* → *Developer settings* → *Fine-grained tokens* → *Generate new token*:
   - *Repository access*: solo `running-deals`;
   - *Permissions* → *Actions*: **Read and write** (nada más);
   - vencimiento: 1 año.

   Si se filtra, solo permite disparar, cancelar o borrar runs y artifacts de este repo. No da acceso a secrets ni permite pushear.
2. **Vault:** Supabase → *SQL Editor* (rol `postgres`) → `select vault.create_secret('<token>', 'github_tick_token', 'workflow_dispatch de tick.yml');`.
3. **Jobs:** pegá y corré [`ops/supabase/tick_trigger.sql`](../ops/supabase/tick_trigger.sql). Es idempotente y crea:
   - `rd-tick-dispatch`, cada 15 min;
   - `rd-cron-cleanup`, diario: borra el historial de pg_cron de más de 7 días.
4. **Vencimiento:** poné la fecha en `config/schedule.yaml` → `ops.github_token_expires` (commit + push). El heartbeat avisa con ⚠️ desde 14 días antes.
5. **Verificá** con las consultas de diagnóstico del final del SQL:
   - `cron.job_run_details` muestra `succeeded`;
   - `net._http_response` muestra `204`;
   - `gh run list --workflow tick.yml --event workflow_dispatch` muestra un run cada 15 min.
6. **Rotación:** token nuevo → `vault.update_secret(...)` (comentado en el SQL) → actualizar `ops.github_token_expires`.
7. **Pausar:** `select cron.unschedule('rd-tick-dispatch');`. Para reactivarlo, volvé a correr el SQL.

El heartbeat muestra "Ticks nube (24 h): N · mayor hueco X". Si algún hueco pasa de 45 min, sale con ⚠️ y la pista de revisar pg_cron o el token. `migrate` no toca los schemas `cron`, `net` ni `vault`, y `data-api-check` verifica que `anon` no llegue a ninguno de los tres.

## 7. Nike en tu Mac (LaunchAgent)

Con `SUPABASE_DB_URL` en `.env` y `gh` logueado:
```bash
scripts/install_launchagent.sh install     # instala (o actualiza) y arranca
scripts/install_launchagent.sh status      # estado, commit de producción y últimas líneas del log
scripts/install_launchagent.sh uninstall   # lo saca (deja ~/.running-deals)
```
- **Nunca corre tu checkout de trabajo.** Corre desde `~/.running-deals/prod`, un clon aparte por HTTPS (el repo es público: sin credenciales). Antes de cada corrida, `~/.running-deals/bin/run-nike.sh` hace `git fetch` + `git reset --hard origin/main` y corre **solo si el CI de ese commit en `main` está en verde** (`gh run list --commit`). Si no, deja una línea `no corre: CI de …` en el log y sale.
- **`.env`:** lee `~/.running-deals/.env` (vía `RD_ENV_FILE`), con **solo** `SUPABASE_DB_URL`, modo 600 y la carpeta en 700. El instalador lo copia del `.env` del repo la primera vez, sin mostrarlo. Está fuera de cualquier checkout, así que un `git reset`/`clean` o un cambio a medio hacer no lo tocan y no queda cerca de un commit. Si rotás la contraseña de `rd_pipeline`, actualizá los dos archivos.
- Nunca migra: si `main` trae una migración que el tick todavía no aplicó, la corrida frena con un error claro hasta el siguiente tick.
- Al cambiar `ops/launchd/` o este script, volvé a correr `install` (el wrapper vive en `~/.running-deals/bin/` y no se actualiza solo).
- Cada 30 min intenta correr Nike, pero `run-once` respeta `min_interval_hours: 6` (45 min en eventos): **como mucho se abre una ventana de Chrome cada 6 h**.
- **Solo enchufada (o en uso):** con batería y la Mac en reposo, la corrida sale con "saltado: en batería" (nada de Chrome con caffeinate en la mochila). Con batería pero usándola (pantalla encendida), corre.
- **Mac dormida:** launchd puede disparar la corrida en un *DarkWake* de pocos segundos (Power Nap). Del 18 al 20/12 la Mac se volvía a dormir en el medio, Supabase cortaba la conexión y las corridas quedaban sin terminar. Ahora el wrapper corre bajo `caffeinate -i -s` (no deja dormir mientras dura; `-s` solo con cargador), y cada corrida tiene un tope duro de 10 min (`max_run_minutes`) que cierra Chrome y la marca `error`. Las que igual quedan colgadas se marcan `abandoned` al arrancar la siguiente (más de 1 h sin terminar). Con la Mac apagada o con la tapa cerrada sin cargador no corre: si pasan 24 h sin corrida ok de Nike, se abre el issue "[alerta] Nike Argentina sin correr".
- Si Cloudflare desafía también en modo visible, la corrida queda `blocked`, y eso se acepta.
- Logs en `~/Library/Logs/running-deals/`. El bronze local de Nike queda en `~/.running-deals/prod/data/raw/`.

## 8. Captura de adidas: Data API y userscript

El userscript inserta las capturas directo en la tabla `manual_captures` con la **publishable key** (rol `anon`). La migración `0002` deja a `anon` con **solo** `INSERT` de 4 columnas en esa tabla:
- RLS con una sola política;
- constraints de URL, código y tamaño;
- tope de 60 capturas por hora.

Todo lo demás sigue cerrado. Antes de instalar el script, verificalo contra tu proyecto:

1. Supabase → *Project Settings* → *Data API*: la Data API tiene que estar habilitada y `public` entre los *Exposed schemas* (es lo que viene por defecto).
2. *Project Settings* → *API Keys*:
   - copiá la **publishable key** (`sb_publishable_…`), **nunca** la secret (`sb_secret_…`), que saltea RLS;
   - copiá también la URL del proyecto (`https://<ref>.supabase.co`).
3. Ponelas en `.env`. Son solo para el chequeo desde tu Mac y **no** van a GitHub Secrets, porque el pipeline no las usa:
   ```
   SUPABASE_URL=https://<ref>.supabase.co
   SUPABASE_PUBLISHABLE_KEY=sb_publishable_…
   ```
4. Corré `uv run running-deals data-api-check`.
   - Tiene que dar ✅ en todo: el INSERT de prueba devuelve 201, la URL ajena 400 (constraint) y el resto queda denegado (SELECT, UPDATE, DELETE, fijar `status`, otras tablas, RPC).
   - Las pruebas de escritura apuntan a filas que no existen, así que nada se modifica.
   - La fila de prueba la rechaza el próximo tick con el motivo "prueba".
5. Instalá el userscript siguiendo el [README](../README.md#captura-asistida-de-adidas).

La publishable key está pensada para usarse en el navegador. Aun así, guardala solo en Tampermonkey (`GM_setValue`): nunca en el repo ni en el archivo del script. Si se filtra, lo peor que se puede hacer con ella es insertar hasta 60 filas por hora en `manual_captures`, y el procesamiento rechaza todo lo que no sea una captura válida de adidas.com.ar. En ese caso, rotala en *API Keys* y volvé a configurar el script.

## 9. healthchecks.io (dead man's switch)

Si el tick deja de correr del todo (pg_cron caído, Actions sin correr, Supabase pausado), nadie escribe el issue que avisaría. Para eso está healthchecks.io: cada tick de la nube que termina bien hace un GET a una URL, y si los pings dejan de llegar, healthchecks.io te avisa por mail.

1. Creá una cuenta en https://healthchecks.io (el plan gratis alcanza) y entrá al proyecto.
2. *Add Check* → nombre `running-deals tick`.
3. *Schedule*: **Simple**, *Period* **15 minutes**, *Grace time* **45 minutes**.
4. *Integrations*: dejá **Email** activado (viene por defecto con tu mail de la cuenta).
5. Copiá la **ping URL** del check (`https://hc-ping.com/<uuid>`). El UUID funciona como secreto: no la pegues en el chat ni en el repo.
6. En GitHub: *Settings → Secrets and variables → Actions → New repository secret* → `HEALTHCHECKS_PING_URL` = esa URL.
7. Verificá: en el próximo tick, el log de *Actions → tick* termina con `healthchecks.io: ok`, y el check pasa a **Up** en el dashboard.

Sin el secret, el tick muestra `healthchecks.io: sin HEALTHCHECKS_PING_URL` y sigue sin error. Un tick que falla no hace ping: si fallan todos durante más de una hora (15 + 45 min), llega el mail.

## 10. Estado y problemas en issues del repo

El tick usa el `GITHUB_TOKEN` del workflow (`issues: write` en `tick.yml`). Crea solo los labels `status`, `alerta` y `revisar`.
- **"Estado de running-deals"** (label `status`, fijado): una vez por día, desde las 21:00, el tick reescribe el cuerpo con el resumen. Al final va el historial de 30 días, colapsado. Solo edita y nunca comenta, así que no notifica. Si querés verlo, *Watch* del repo o el issue fijado.
- **"[alerta] …"** (label `alerta`): uno por tipo de problema. Los tipos son:
  - Nike sin corrida ok > 24 h;
  - una tienda con 3 corridas seguidas blocked/error/abandoned o con 0 listings;
  - hueco de ticks > 45 min (en las últimas 3 h);
  - token del disparador a 14 días de vencer;
  - base > 80 %;
  - capturas pendientes > 1 h.

  Si ya hay uno abierto de ese tipo, el tick actualiza el cuerpo. Cuando se resuelve, comenta "Resuelto" y lo cierra. GitHub te notifica la apertura (*Watch → Custom → Issues* o *All activity*).
- **"[revisar] códigos y variantes nuevas"** (label `revisar`): códigos sin mapear y variantes de los últimos 30 días, con link y comando sugerido. Se actualiza una vez por día y se cierra cuando no queda nada.
- Los modelos adidas **nunca capturados y sin URL** aparecen en el estado diario, no como empujón. Al capturar una vez la página, la URL queda guardada sola (la del listing de `adidas_manual`).

## Mantenimiento y problemas comunes

- **El issue de estado no se actualizó hoy / llegó el mail de healthchecks.io.** Mirá *Actions → tick*. Puede ser:
  - el cron deshabilitado: GitHub lo apaga tras 60 días sin actividad en repos públicos. La rama `status` recibe commits para evitarlo, pero si pasa, el botón *Enable workflow* lo reactiva;
  - un secret vencido;
  - Supabase pausado.
- **Supabase Free se pausa** tras una semana sin actividad de base de datos. Las corridas cada 3 h lo evitan. Si igual se pausa, *Restore* desde el dashboard.
- **Tamaño de la base:** el resumen muestra MB usados y % sobre 500 MB, con ⚠️ desde el 80 %. Los snapshots se guardan solo cuando algo cambia, así que el crecimiento es chico.
- **Rotar la contraseña de `rd_pipeline`:** en el SQL editor, `ALTER ROLE rd_pipeline WITH PASSWORD '…';`. Después actualizá `.env` y el secret `SUPABASE_DB_URL`.
- **El push a `status` falla con 403:** *Settings → Actions → General → Workflow permissions* → "Read and write permissions".
- **Correr una tienda ya:** *Run workflow* con `force_store` (por ejemplo, `dexter`). Nike no se puede: no corre en la nube.
- **Capturas de adidas trabadas en `pending`:** el heartbeat avisa si hay pendientes de hace más de 1 h (el cron estaría parado). También se pueden procesar a mano: `uv run running-deals captures --process`.
- **Los logs y artifacts de un repo público son públicos.** Solo contienen precios, URLs de tiendas y el resumen; ningún secreto (GitHub además los enmascara).
