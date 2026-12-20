"""CLI de running-deals (typer)."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from running_deals import logging as rd_logging
from running_deals.capture import data_api
from running_deals.capture.process import CaptureBatch, process_pending
from running_deals.config import (
    CONFIG_DIR,
    DATA_DIR,
    EventWindow,
    Where,
    load_bank_promos,
    load_rules,
    load_schedule,
    load_size_charts,
    load_stores,
    load_tracked,
)
from running_deals.domain import DISPLAY_TZ, CollectorReport, ListingStatus
from running_deals.env import in_github_actions, load_dotenv
from running_deals.money import fmt_ars
from running_deals.notify import github, healthchecks, telegram
from running_deals.offers.engine import RULE_LABELS
from running_deals.offers.run import (
    ENV_FLAG,
    OffersContext,
    OffersResult,
    alerts_enabled,
    preview_messages,
    run_offers,
)
from running_deals.ops import heartbeat_telegram_enabled, run_ops, status_text
from running_deals.runner import COLLECTORS, Runner, RunResult
from running_deals.scheduler import Schedule
from running_deals.sizing import SizeNormalizer
from running_deals.storage.base import CAPTURE_STATUSES
from running_deals.storage.factory import describe as describe_storage
from running_deals.storage.factory import open_storage
from running_deals.storage.raw import RawStore
from running_deals.storage.sql import SqlStorage
from running_deals.tick import CapturesHook, HeartbeatHook, OffersHook, TickResult, run_tick
from running_deals.tracked_edit import add_model, add_style_code, infer_brand

app = typer.Typer(
    help="Detector de ofertas reales de zapatillas de running (AR).", no_args_is_help=True
)
console = Console()
TZ = DISPLAY_TZ


def _storage() -> SqlStorage:
    return open_storage()


@app.callback()
def _main(
    log_level: Annotated[str, typer.Option(help="Nivel de log")] = "WARNING",
    json_logs: Annotated[bool, typer.Option(help="Logs en JSON (stderr)")] = True,
) -> None:
    load_dotenv()
    rd_logging.configure(log_level.upper(), json_logs=json_logs)


@app.command("init-db")
def init_db() -> None:
    """Crea el schema y carga modelos y tiendas desde config/."""
    st = _storage()
    st.init_schema()
    st.sync_stores(load_stores().stores)
    st.sync_models(load_tracked().models)
    console.print(f"Base lista: [bold]{describe_storage()}[/]")


@app.command()
def migrate() -> None:
    """Aplica las migraciones de Postgres pendientes y cierra la Data API (idempotente)."""
    st = _storage()
    from running_deals.storage.postgres import PostgresStorage

    if not isinstance(st, PostgresStorage):
        console.print(f"[yellow]{describe_storage()}: SQLite no usa migraciones (init-db).[/]")
        st.init_schema()
        return
    if not in_github_actions():
        console.print(
            "[red]migrate en Postgres solo corre en el tick de GitHub Actions (después del push a "
            "main; `gh workflow run tick.yml` para no esperar). Las corridas locales nunca "
            "migran.[/]"
        )
        raise typer.Exit(code=1)
    applied = st.migrate()
    st.sync_stores(load_stores().stores)
    st.sync_models(load_tracked().models)
    msg = ", ".join(applied) if applied else "ninguna pendiente"
    console.print(f"{describe_storage()}: migraciones aplicadas: {msg}")


def _runner(st: SqlStorage) -> Runner:
    tracked = load_tracked()
    st.init_schema()
    st.sync_stores(load_stores().stores)
    st.sync_models(tracked.models)
    schedule = Schedule(load_schedule())
    return Runner(
        stores=load_stores(),
        tracked=tracked,
        sizes=SizeNormalizer(load_size_charts(), tracked.user.target_sizes),
        storage=st,
        raw=RawStore(DATA_DIR / "raw"),
        in_event=schedule.in_event,
        event_interval=schedule.event_interval,
    )


def _print_results(results: list[RunResult], *, verbose: bool) -> None:
    t = Table(title="Corridas")
    for col in ("tienda", "estado", "listings", "snapshots (nuevos/igual)", "requests", "error"):
        t.add_column(col)
    for r in results:
        color = {
            "ok": "green",
            "partial": "yellow",
            "blocked": "red",
            "error": "red",
            "skipped": "dim",
        }[r.status.value]
        t.add_row(
            r.store,
            f"[{color}]{r.status.value}[/]",
            str(r.n_listings),
            f"{r.n_snapshots}/{r.n_unchanged}" + (f" ({r.n_gone} sin stock)" if r.n_gone else ""),
            str(r.n_requests),
            (r.error or "")[:100],
        )
    console.print(t)
    report = CollectorReport()
    for r in results:
        report.merge(r.report)
    _print_report(report, verbose=verbose)


def _print_report(report: CollectorReport, *, verbose: bool) -> None:
    if report.unmapped:
        t = Table(
            title="Códigos sin mapear (mapealos con `running-deals map-code CODE --model ...`)"
        )
        for col in ("tienda", "código", "título", "sugerencia", "url"):
            t.add_column(col)
        for x in report.unmapped:
            if x.suggested_new_model:
                hint = f"[cyan]variante nueva: {x.suggested_new_model}[/] (add-model)"
            elif x.unmapped_reason:
                hint = f"[red]desvinculado: {x.unmapped_reason}[/]"
            else:
                hint = x.suggested_model or ""
            t.add_row(x.store, x.style_code or "[red]sin código[/]", x.title, hint, x.url)
        console.print(t)
    if report.seller_conflicts:
        console.print("[yellow]Sellers con stock y precios distintos:[/]")
        for c in report.seller_conflicts:
            console.print(f"  • {c}")
    if report.size_issues:
        console.print("[yellow]Talles no comparables (quedan en NULL, sin alertas):[/]")
        for issue in report.size_issues:
            console.print(f"  • {issue}")
    for n in report.notes:
        console.print(f"[yellow]•[/] {n}")
    if report.skipped:
        console.print(
            f"[dim]{len(report.skipped)} productos descartados (otra variante, mujer, etc.)"
            f"{':' if verbose else '; usá --verbose para verlos'}[/]"
        )
        if verbose:
            for s in report.skipped:
                console.print(f"  [dim]- {s}[/]")


StoreOpt = Annotated[str | None, typer.Option("--store", help="Solo esta tienda (newsport, nike)")]
VerboseOpt = Annotated[bool, typer.Option("--verbose", "-v", help="Mostrar descartados")]
WhereOpt = Annotated[
    str,
    typer.Option(
        "--where", help="cloud (GitHub Actions) o local (la Mac): filtra por runs_in de cada tienda"
    ),
]


def _where(value: str) -> Where:
    if value not in ("cloud", "local"):
        raise typer.BadParameter("--where tiene que ser cloud o local")
    return "cloud" if value == "cloud" else "local"


@app.command()
def discover(
    store: StoreOpt = None, verbose: VerboseOpt = False, where: WhereOpt = "local"
) -> None:
    """Busca listings de los modelos trackeados (sin guardar precios)."""
    st = _storage()
    results = asyncio.run(_runner(st).run_all(store, snapshots=False, where=_where(where)))
    _print_results(results, verbose=verbose)


@app.command("run-once")
def run_once(
    store: StoreOpt = None,
    verbose: VerboseOpt = False,
    force: Annotated[
        bool, typer.Option("--force", help="Ignora min_interval_hours de la tienda")
    ] = False,
    where: WhereOpt = "local",
) -> None:
    """Una corrida completa: discover + precios por talle de cada listing."""
    st = _storage()
    try:
        results = asyncio.run(_runner(st).run_all(store, force=force, where=_where(where)))
    except (KeyError, ValueError) as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(code=2) from e
    _print_results(results, verbose=verbose)
    if any(r.status.value in ("blocked", "error") for r in results):
        raise typer.Exit(code=1)


def _write_status(path: Path | None, res: TickResult) -> None:
    """Solo si el tick hizo algo: el workflow commitea este archivo a la rama `status`."""
    if path is None or not res.did_something:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    status = res.to_status(os.environ.get("GITHUB_RUN_ID"))
    path.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@app.command()
def tick(
    where: WhereOpt = "cloud",
    force_store: Annotated[
        list[str] | None, typer.Option("--force-store", help="Correr esta tienda ya (repetible)")
    ] = None,
    heartbeat_now: Annotated[
        bool, typer.Option("--heartbeat-now", help="Mandar el heartbeat aunque no sea la hora")
    ] = False,
    status_file: Annotated[
        Path | None, typer.Option("--status-file", help="Escribe el resumen en JSON (si hizo algo)")
    ] = None,
    verbose: VerboseOpt = False,
) -> None:
    """Un tick del scheduler: corre las tiendas vencidas según config/schedule.yaml."""
    st = _storage()
    runner = _runner(st)
    schedule = Schedule(load_schedule())
    now = datetime.now(UTC)
    try:
        res = asyncio.run(
            run_tick(
                runner,
                st,
                schedule,
                where=_where(where),
                now=now,
                force_stores=force_store or [],
                heartbeat=_heartbeat_hook(st, schedule),
                force_heartbeat=heartbeat_now,
                captures=_captures_hook(st, runner),
                offers=_offers_hook(st, runner),
            )
        )
    except (KeyError, ValueError) as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(code=2) from e
    finally:
        st.close()
    if res.event:
        console.print(f"[bold magenta]Ventana de evento: {res.event}[/]")
    if res.captures is not None and res.captures.total:
        _print_batch(res.captures)
    if res.captures_error:
        console.print(f"[red]Capturas: {res.captures_error}[/]")
    if not res.due:
        console.print(f"[dim]{describe_storage()}: nada vencido ({where}).[/]")
    for d in res.due:
        console.print(f"• {d.store}: {d.reason}")
    if res.results:
        _print_results(res.results, verbose=verbose)
    if res.offers is not None:
        _print_offers(res.offers, dry_run=False)
    if res.offers_error:
        console.print(f"[red]Reglas de ofertas: {res.offers_error}[/]")
    if res.heartbeat:
        console.print(f"Heartbeat: {res.heartbeat}")
    _write_status(status_file, res)
    if res.failed:
        raise typer.Exit(code=1)
    if where == "cloud":
        console.print(f"healthchecks.io: {healthchecks.ping()}")


def _automatic_stores() -> list[str]:
    return [k for k, c in load_stores().stores.items() if c.enabled and c.platform in COLLECTORS]


def _heartbeat(st: SqlStorage, schedule: Schedule, now: datetime, *, force: bool) -> str | None:
    """Avisos operativos del tick: alertas en issues, estado diario (issue) y, solo con
    RD_HEARTBEAT_TELEGRAM=true, el heartbeat por Telegram."""
    gh = github.from_env()
    client = telegram.from_env() if heartbeat_telegram_enabled() else None
    try:
        return run_ops(
            st,
            load_stores(),
            schedule.cfg,
            load_tracked(),
            now,
            automatic=_automatic_stores(),
            gh=gh,
            telegram=client,
            daily_due=schedule.heartbeat_due,
            force_daily=force,
        )
    finally:
        if client is not None:
            client.close()
        if gh is not None:
            gh.close()


def _heartbeat_hook(st: SqlStorage, schedule: Schedule) -> HeartbeatHook:
    return lambda now, force: _heartbeat(st, schedule, now, force=force)


@app.command("heartbeat")
def heartbeat_cmd(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Mostrar sin publicar")] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Publicar el estado aunque no sea la hora")
    ] = False,
) -> None:
    """Estado diario: el texto que va al issue "Estado de running-deals" (y a Telegram solo con
    RD_HEARTBEAT_TELEGRAM=true). Con --force lo publica ya (en local, sin GITHUB_TOKEN, no hay
    issue: solo Telegram si está activado)."""
    st = _storage()
    now = datetime.now(UTC)
    schedule = Schedule(load_schedule())
    try:
        if dry_run:
            console.print(
                status_text(
                    st,
                    load_stores(),
                    schedule.cfg,
                    load_tracked(),
                    now,
                    automatic=_automatic_stores(),
                ),  # fmt: skip
                markup=False,
                highlight=False,
            )
            return
        res = _heartbeat(st, schedule, now, force=force)
    finally:
        st.close()
    console.print(res or "[dim]todavía no es la hora (o ya se publicó hoy); usá --force[/]")
    if res and res.startswith("error"):
        raise typer.Exit(code=1)


@app.command("telegram-chat-id")
def telegram_chat_id() -> None:
    """Muestra los chats que le escribieron al bot (para cargar TELEGRAM_CHAT_ID)."""
    client = telegram.from_env(require_chat=False)
    if client is None:
        console.print("[red]Falta TELEGRAM_BOT_TOKEN en .env[/]")
        raise typer.Exit(code=1)
    try:
        chats = client.chats()
    except telegram.TelegramError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(code=1) from e
    finally:
        client.close()
    if not chats:
        console.print("Ningún mensaje todavía: escribile cualquier cosa al bot y volvé a correrlo.")
    for c in chats:
        console.print(f"TELEGRAM_CHAT_ID={c.id}   ({c.name})")


@app.command("telegram-test")
def telegram_test() -> None:
    """Manda un mensaje de prueba."""
    client = telegram.from_env()
    if client is None:
        console.print("[red]Faltan TELEGRAM_BOT_TOKEN y/o TELEGRAM_CHAT_ID en .env[/]")
        raise typer.Exit(code=1)
    try:
        client.send("running-deals: prueba de Telegram ✓")
    except telegram.TelegramError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(code=1) from e
    finally:
        client.close()
    console.print("Enviado ✓")


# ---------------- captura asistida de adidas ----------------


def _captures_hook(st: SqlStorage, runner: Runner) -> CapturesHook:
    return lambda now: process_pending(
        st, runner.raw, tracked=runner.tracked, stores=runner.stores, sizes=runner.sizes, now=now
    )


def _offers_ctx(runner: Runner | None = None) -> OffersContext:
    return OffersContext(
        tracked=runner.tracked if runner else load_tracked(),
        rules=load_rules(),
        promos=load_bank_promos(),
        stores=runner.stores if runner else load_stores(),
    )


def _offers_hook(st: SqlStorage, runner: Runner) -> OffersHook:
    def hook(now: datetime, event: EventWindow | None) -> OffersResult:
        client = telegram.from_env() if alerts_enabled() else None
        try:
            return run_offers(
                st,
                _offers_ctx(runner),
                now=now,
                event=event,
                client=client,
                enabled=alerts_enabled(),
            )
        finally:
            if client is not None:
                client.close()

    return hook


def _print_offers(r: OffersResult, *, dry_run: bool) -> None:
    state = "envío activado" if r.enabled else f"envío apagado ({ENV_FLAG} != true)"
    console.print(
        f"Ofertas: {r.evaluated} talles míos con stock · {r.hits} cumplen reglas · "
        f"{r.new} alertas nuevas · {r.kept} siguen abiertas · {r.closed} cerradas · "
        f"{r.suppressed} en cooldown · {r.sent} mandadas · {state}"
    )
    if r.nudge:
        console.print(f"Empujón de adidas: {r.nudge}")
    for e in r.errors:
        console.print(f"[red]Telegram: {e}[/]")
    if dry_run:
        for m in r.messages:
            console.print("")
            console.print(m, markup=False, highlight=False)


def _print_batch(b: CaptureBatch) -> None:
    parts = " · ".join(f"{n} {k}" for k, n in sorted(b.counts.items()))
    console.print(f"Capturas de adidas: {parts} — {b.n_snapshots} snapshots nuevos")
    for issue in b.issues:
        console.print(f"  [yellow]talle:[/] {issue}")


@app.command()
def captures(
    limit: Annotated[int, typer.Option(help="Máximo de filas")] = 20,
    status: Annotated[
        str | None, typer.Option(help=f"Filtrar por estado: {', '.join(CAPTURE_STATUSES)}")
    ] = None,
    process: Annotated[
        bool, typer.Option("--process", help="Procesar ya las pendientes (sin esperar al tick)")
    ] = False,
) -> None:
    """Capturas manuales de adidas (userscript): estado, precio y mi talle."""
    if status is not None and status not in CAPTURE_STATUSES:
        console.print(f"[red]estado desconocido: {status}[/]")
        raise typer.Exit(code=2)
    st = _storage()
    try:
        if process:
            runner = _runner(st)
            batch = _captures_hook(st, runner)(datetime.now(UTC))
            if batch.total:
                _print_batch(batch)
            else:
                console.print("[dim]No había capturas pendientes.[/]")
        rows = st.captures(limit=limit, status=status)
    finally:
        st.close()
    if not rows:
        console.print("Sin capturas todavía (abrí un producto en adidas.com.ar con el userscript).")
        return
    t = Table(title="Capturas de adidas.com.ar")
    for col in (
        "id",
        "recibida (Córdoba)",
        "código",
        "modelo",
        "venta",
        "lista",
        "mi talle",
        "estado",
        "detalle",
    ):
        t.add_column(col)
    colors = {"processed": "green", "duplicate": "dim", "rejected": "yellow", "error": "red"}
    for c in rows:
        color = colors.get(c.status, "cyan")
        t.add_row(
            str(c.id),
            c.received_at.astimezone(TZ).strftime("%Y-%m-%d %H:%M"),
            c.style_code,
            c.model_name or "[dim]sin mapear[/]",
            fmt_ars(c.sale_price) if c.sale_price is not None else "",
            fmt_ars(c.list_price) if c.list_price is not None else "",
            c.my_size or "",
            f"[{color}]{c.status}[/]",
            (c.error or "")[:60],
        )
    console.print(t)
    pending = sum(1 for c in rows if c.status in ("pending", "processing"))
    if pending:
        console.print(f"[dim]{pending} pendiente(s): se procesan en el próximo tick (≤ 15 min).[/]")


@app.command("data-api-check")
def data_api_check() -> None:
    """Verifica contra Supabase que la publishable key solo pueda insertar en manual_captures."""
    try:
        url, key = data_api.validate(
            os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_PUBLISHABLE_KEY")
        )
    except data_api.DataApiConfigError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(code=2) from e
    import httpx

    with httpx.Client(timeout=20) as client:
        try:
            checks = data_api.run_checks(client, url, key)
        except httpx.HTTPError as e:
            console.print(f"[red]No se pudo hablar con Supabase: {type(e).__name__}[/]")
            raise typer.Exit(code=1) from None
    t = Table(title="Data API con la publishable key (rol anon)")
    for col in ("prueba", "esperado", "HTTP", "código", ""):
        t.add_column(col)
    for c in checks:
        t.add_row(c.name, c.expect, str(c.status), c.code or "", "✅" if c.ok else "❌")
    console.print(t)
    if all(c.ok for c in checks):
        console.print("✅ Todo en orden: anon solo puede insertar en manual_captures.")
        console.print("[dim]La fila de prueba la rechaza el próximo tick (motivo: prueba).[/]")
    else:
        console.print(
            "[red]❌ Hay permisos de más o de menos: no instales el userscript todavía.[/]"
        )
        raise typer.Exit(code=1)


@app.command()
def history(
    model: Annotated[str, typer.Option("--model", help='Nombre del modelo, ej "Nike Alphafly 3"')],
    size_us: Annotated[
        str | None, typer.Option("--size-us", help="Talle US de hombre, ej 10.5")
    ] = None,
    store: StoreOpt = None,
    limit: Annotated[int, typer.Option(help="Máximo de filas")] = 100,
) -> None:
    """Evolución del precio de un modelo (por tienda, código y talle)."""
    rows = _storage().history(model, size_us=size_us, store=store, limit=limit)
    if not rows:
        console.print("Sin datos para ese filtro.")
        raise typer.Exit()
    t = Table(title=f"{model}" + (f" — US {size_us}" if size_us else ""))
    for col in (
        "fecha (Córdoba)",
        "tienda",
        "código",
        "color",
        "talle",
        "US",
        "lista",
        "venta",
        "%",
        "stock",
    ):
        t.add_column(col)
    for r in rows:
        pct = 100 * (r.list_price - r.sale_price) / r.list_price if r.list_price else 0
        t.add_row(
            r.ts.astimezone(TZ).strftime("%Y-%m-%d %H:%M"),
            r.store,
            r.style_code or "-",
            (r.color_name or "-")[:30],
            f"{r.size_raw} ({r.size_system})",
            r.size_us or "[dim]?[/]",
            fmt_ars(r.list_price),
            fmt_ars(r.sale_price),
            f"[green]-{pct:.0f}%[/]" if pct >= 1 else "",
            (
                ("sí" if r.stock_qty is None else str(r.stock_qty))
                if r.in_stock
                else "[dim]sin stock[/]"
            ),
        )
    console.print(t)


@app.command()
def sizes() -> None:
    """Muestra el mapeo de talles vigente y la propuesta para Nike."""
    tracked, charts = load_tracked(), load_size_charts()
    norm = SizeNormalizer(charts, tracked.user.target_sizes)
    fit = tracked.user.reference_fit
    foot, chart = norm.reference_foot_length(fit)
    proposal = norm.nike_sizes_for_foot(foot)
    console.print(
        f"Referencia: {fit.brand} {fit.model} — "
        + ", ".join(f"{k.upper()} {v}" for k, v in fit.labels.items())
    )
    console.print(f"Largo de pie (tabla {chart}): [bold]{foot} cm[/]")
    t = Table(title="Talles objetivo (US hombre)")
    for col in ("marca", "configurado", "estado", "nota"):
        t.add_column(col)
    ad = tracked.user.target_sizes["adidas"]
    t.add_row(
        "adidas",
        f"AR {'/'.join(ad.ar)} · UK {'/'.join(ad.uk)} · US {'/'.join(ad.us)}",
        "[green]exacto[/]",
        "match directo de etiqueta en el sistema de cada tienda; sin conversión",
    )
    nike_cfg = ", ".join(tracked.user.target_sizes["nike"].us) or "[dim](vacío)[/]"
    state = (
        "[green]confirmado[/]"
        if tracked.user.nike_confirmed
        else "[yellow]SIN CONFIRMAR: no se usa en alertas[/]"
    )
    t.add_row(
        "nike",
        nike_cfg,
        state,
        f"propuesta: {' / '.join(proposal.sizes_us)} "
        f"(largo de pie {foot} cm, tabla {proposal.source_chart})",
    )
    console.print(t)

    t2 = Table(title="Conversión por tienda")
    for col in ("tienda", "sistema", "cómo se obtiene size_us"):
        t2.add_column(col)
    stores = load_stores().stores
    for key, s in stores.items():
        if s.sfcc is not None:
            t2.add_row(
                key,
                s.sfcc.size_system.value,
                "adidas: match directo de etiqueta AR (43 -> US 10.5; si el tooltip contradice, "
                "NULL); nike: US del tooltip de cada talle; sin US claro -> NULL + reporte",
            )
            continue
        if s.vtex is None:
            t2.add_row(key, "-", "sin collector automático")
            continue
        if s.vtex.size_system.value == "US":
            how = "directo (unisex 'H x / M y' -> H)"
        else:
            flags = charts.newsport_refid_heuristic
            how = "adidas: match directo de etiqueta AR (43 -> US 10.5), resto NULL; " + "; ".join(
                f"{b}: "
                + (
                    f"sufijo RefId/10 (solo hombre/unisex), validado contra {f.validated_against}"
                    if f.enabled
                    else f"NULL ({f.reason})"
                )
                for b, f in flags.items()
            )
        t2.add_row(key, s.vtex.size_system.value, how)
    console.print(t2)


@app.command("map-code")
def map_code(
    code: Annotated[str, typer.Argument(help="Código de artículo, ej KJ0774 o HF6412-001")],
    model: Annotated[str, typer.Option("--model", help="Nombre exacto del modelo en tracked.yaml")],
) -> None:
    """Asigna un código a un modelo: lo agrega a tracked.yaml y vincula los listings existentes."""
    try:
        canonical = add_style_code(CONFIG_DIR / "tracked.yaml", model, code)
    except (KeyError, ValueError) as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(code=1) from e
    st = _storage()
    st.init_schema()
    tracked = load_tracked()
    st.sync_models(tracked.models)
    st.map_code(canonical, tracked.model_named(model).name)  # sync_models ya suele vincularlos
    total = [x for x in st.listings() if x.listing.style_code == canonical]
    console.print(
        f"{canonical} → {tracked.model_named(model).name}. Listings vinculados: {len(total)}."
    )
    still = [x for x in st.listings() if x.listing.status is ListingStatus.UNMAPPED]
    if still:
        console.print(f"[dim]Quedan {len(still)} listings sin mapear.[/]")


def _split(value: str | None) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


@app.command("add-model")
def add_model_cmd(
    name: Annotated[
        str, typer.Argument(help='Nombre del modelo, ej "adidas Adizero Evo SL Woven"')
    ],
    codes: Annotated[
        str, typer.Option("--codes", help="Códigos separados por coma: JR4728,JR2024")
    ],
    search_terms: Annotated[
        str, typer.Option("--search-terms", help='Términos separados por coma: "evo sl woven, ..."')
    ],
    exclude_terms: Annotated[
        str | None, typer.Option("--exclude-terms", help="Términos a excluir, separados por coma")
    ] = None,
    brand: Annotated[
        str | None, typer.Option("--brand", help="adidas o nike (si no, sale del nombre)")
    ] = None,
) -> None:
    """Crea un modelo en tracked.yaml (conservando comentarios) y vincula los listings existentes.

    Para las variantes que lista el heartbeat ("Variantes nuevas detectadas"): nunca se crean solas.
    """
    path = CONFIG_DIR / "tracked.yaml"
    code_list = _split(codes)
    try:
        b = brand or infer_brand(name, code_list)
        canonical = add_model(
            path,
            name,
            brand=b,
            codes=code_list,
            search_terms=_split(search_terms),
            exclude_terms=_split(exclude_terms),
        )
    except (KeyError, ValueError) as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(code=1) from e
    tracked = load_tracked()  # valida el yaml que se acaba de escribir
    st = _storage()
    st.init_schema()
    st.sync_models(tracked.models)  # vincula los listings que ya tienen esos códigos
    linked = [x for x in st.listings() if x.listing.style_code in canonical]
    console.print(f"{name} ({b}): {', '.join(canonical)}. Listings vinculados: {len(linked)}.")


if __name__ == "__main__":
    app()


@app.command()
def rules(
    send_test: Annotated[
        bool,
        typer.Option("--send-test", help="Mandar a Telegram las ofertas de ahora con [PRUEBA]"),
    ] = False,
    code: Annotated[
        str | None, typer.Option(help="Con --send-test: solo este código (ej. FD8311-800)")
    ] = None,
    show_all: Annotated[
        bool, typer.Option("--all", help="Tabla con cada talle que cumple, con historia y flags")
    ] = False,
) -> None:
    """Reglas de ofertas en seco: qué alertas y empujones saldrían ahora (no escribe nada)."""
    st = _storage()
    now = datetime.now(UTC)
    ctx = _offers_ctx()
    try:
        if send_test:
            msgs = preview_messages(st, ctx, now=now, code=code)
            if not msgs:
                console.print("[yellow]No hay ofertas ahora (nada para mandar).[/]")
                raise typer.Exit(code=1)
            client = telegram.from_env()
            if client is None:
                console.print("[red]Faltan TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID en .env[/]")
                raise typer.Exit(code=2)
            try:
                for m in msgs:
                    client.send(m)
            except telegram.TelegramError as e:
                console.print(f"[red]Telegram: {e}[/]")
                raise typer.Exit(code=1) from e
            finally:
                client.close()
            console.print(f"Mandados {len(msgs)} mensajes [PRUEBA]:", markup=False)
            for m in msgs:
                console.print("")
                console.print(m, markup=False, highlight=False)
            return
        res = run_offers(
            st,
            ctx,
            now=now,
            event=Schedule(load_schedule()).event_at(now),
            client=None,
            enabled=alerts_enabled(),
            dry_run=True,
        )
        if show_all:
            _print_evaluation(st, ctx, now)
    finally:
        st.close()
    _print_offers(res, dry_run=True)


def _print_evaluation(st: SqlStorage, ctx: OffersContext, now: datetime) -> None:
    from running_deals.offers.engine import evaluate

    ev = evaluate(
        st.rule_points(), st.reference_rows(), tracked=ctx.tracked, rules=ctx.rules, now=now
    )
    t = Table(title="Talles míos con stock que cumplen alguna regla (antes del antispam)")
    for col in (
        "modelo",
        "talle",
        "código",
        "tienda",
        "venta",
        "lista",
        "desc.",
        "hist.",
        "reglas",
    ):
        t.add_column(col)
    for h in sorted(ev.hits, key=lambda h: (h.model, h.size_us, h.sale)):
        t.add_row(
            h.model,
            h.size_us,
            h.code,
            h.store,
            fmt_ars(h.sale),
            fmt_ars(h.list_price),
            f"{h.discount * 100:.0f} %",
            f"{h.history_days:.1f} d",
            ", ".join(RULE_LABELS.get(r, r) for r in h.rules)
            + (f" [{', '.join(h.flags)}]" if h.flags else ""),
        )
    console.print(t)
    console.print(f"{ev.evaluated} talles míos con stock evaluados")
    for x in ev.excluded:
        console.print(f"[dim]excluido: {x}[/]")
