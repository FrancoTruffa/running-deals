"""De los hits a alertas: agrupación, antispam y texto de Telegram.

- **Entrada** = modelo + talle + código, al precio más bajo entre tiendas. Todas las tiendas que lo
  tienen a ese precio van juntas (Dexter / Stock Center comparten catálogo y precios).
- **Antispam** (tabla `alerts`): una entrada con alerta abierta no se repite salvo que baje
  `min_drop`. Una alerta se cierra cuando su talle se ve fresco y ya no cumple (volvió a lista o sin
  stock); después de cerrada no se vuelve a avisar hasta `cooldown_hours`.
- **Mensaje** = uno por modelo: "Adios Pro 4 · US 10.5 · desde $X en <color> (<tienda>)", con
  cada código en oferta, los links de cada tienda y desde cuándo está a ese precio. El mismo
  código + precio + tiendas en mis dos talles va en una línea ("US 10.5 / 11").
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from running_deals.config import AntispamConfig, BankPromosConfig, StoresConfig
from running_deals.domain import DISPLAY_TZ
from running_deals.money import fmt_ars
from running_deals.offers.bank import best_effective
from running_deals.offers.engine import RULE_LABELS, Hit
from running_deals.storage.base import AlertRow

REF_SOURCES = {
    "nike_official": "nike.com.ar oficial",
    "manual_capture": "adidas.com.ar (captura)",
    "ml_official_store": "tienda oficial en ML",
    "reseller_max_list": "lista máxima entre revendedores",
}


def entries(hits: list[Hit]) -> list[list[Hit]]:
    """Agrupa por clave (modelo|talle|código) y se queda con las tiendas al precio más bajo."""
    by_key: dict[str, list[Hit]] = defaultdict(list)
    for h in hits:
        by_key[h.akey].append(h)
    out = []
    for group in by_key.values():
        best = min(h.sale for h in group)
        out.append(sorted((h for h in group if h.sale == best), key=lambda h: h.store))
    return sorted(out, key=lambda g: (g[0].model, g[0].size_us, g[0].sale))


def to_alert(group: list[Hit], now: datetime) -> AlertRow:
    h = group[0]
    rules = sorted({r for x in group for r in x.rules}, key=list(RULE_LABELS).index)
    flags = sorted({f for x in group for f in x.flags})
    ref = next((x.reference for x in group if x.reference), None)
    details: dict[str, Any] = {
        "min_90": min((x.min_90 for x in group if x.min_90), default=None),
        "median_60": h.median_60,
        "colors_list": h.colors_list,
        "reference_age_days": ref.age_days if ref else None,
        "history_days": round(max(x.history_days for x in group), 2),
        "first_ts": min(x.first_ts for x in group if x.first_ts).isoformat()
        if any(x.first_ts for x in group)
        else None,
        "prev_min": min((x.prev_min for x in group if x.prev_min), default=None),
    }
    return AlertRow(
        created_at=now,
        akey=h.akey,
        model_name=h.model,
        size_us=h.size_us,
        style_code=h.code,
        color_name=h.color,
        rules=rules,
        flags=flags,
        sale_price=h.sale,
        list_price=max(x.list_price for x in group),
        reference_price=ref.reference_price if ref else None,
        reference_source=ref.source if ref else None,
        price_since=min(x.since for x in group),
        stores=[
            {
                "store": x.store,
                "kind": x.store_kind,
                "url": x.url,
                "size_raw": x.size_raw,
                "since": x.since.isoformat(),
                **({"since_first": "1"} if x.since_first else {}),
            }
            for x in group
        ],
        details={k: v for k, v in details.items() if v is not None},
    )


@dataclass
class AntispamPlan:
    new: list[AlertRow] = field(default_factory=list)  # a insertar (y mandar si está activado)
    close: list[AlertRow] = field(default_factory=list)  # ya no cumplen: se cierran
    kept: list[AlertRow] = field(default_factory=list)  # siguen abiertas, sin novedad
    suppressed: list[str] = field(default_factory=list)  # en cooldown


def plan(
    groups: list[list[Hit]],
    history: list[AlertRow],
    *,
    fresh_keys: set[str],
    cfg: AntispamConfig,
    now: datetime,
) -> AntispamPlan:
    out = AntispamPlan()
    open_by_key = {a.akey: a for a in history if a.closed_at is None}
    last_closed: dict[str, datetime] = {}
    for a in history:
        if a.closed_at is not None:
            last_closed[a.akey] = max(a.closed_at, last_closed.get(a.akey, a.closed_at))
    seen: set[str] = set()
    for group in groups:
        alert = to_alert(group, now)
        seen.add(alert.akey)
        prev = open_by_key.get(alert.akey)
        if prev is not None:
            if alert.sale_price <= prev.sale_price * (1 - cfg.min_drop):
                out.close.append(prev)  # bajó más: la nueva reemplaza a la anterior
                out.new.append(alert)
            else:
                out.kept.append(prev)
            continue
        closed = last_closed.get(alert.akey)
        if closed is not None and now - closed < timedelta(hours=cfg.cooldown_hours):
            out.suppressed.append(alert.akey)
            continue
        out.new.append(alert)
    for key, prev in open_by_key.items():
        if key not in seen and key in fresh_keys:
            out.close.append(prev)
    return out


# ---------------- texto ----------------


def _short(model: str) -> str:
    return model.removeprefix("adidas ").removeprefix("Adizero ")


def _day(ts: datetime) -> str:
    return ts.astimezone(DISPLAY_TZ).strftime("%d/%m")


def _sizes(alerts: list[AlertRow]) -> str:
    sizes = sorted({a.size_us for a in alerts}, key=float)
    return "US " + " / ".join(sizes)


def _store_name(stores: StoresConfig, key: str) -> str:
    cfg = stores.stores.get(key)
    return cfg.name if cfg else key


def _same_offer(a: AlertRow) -> tuple[str, int, tuple[str, ...]]:
    return (a.style_code, a.sale_price, tuple(sorted(s["url"] for s in a.stores)))


def _pct(part: int, whole: int) -> int:
    return round(100 * (1 - part / whole)) if whole else 0


def _color_head(color: str | None, code: str) -> str:
    """Solo la primera parte del color ("Naranja láser/Limón pulso/…" -> "Naranja láser")."""
    if not color:
        return code
    return color.split("/")[0].strip() or code


def why(a: AlertRow) -> str:
    """El motivo en lenguaje simple. Los nombres técnicos de las reglas quedan en `alerts.rules`."""
    parts = []
    pct = _pct(a.sale_price, a.list_price)
    if pct >= 1:
        parts.append(f"{pct}% abajo de lista")
    d = a.details
    if "color" in a.rules and d.get("colors_list"):
        parts.append(f"los otros colores siguen a {fmt_ars(int(d['colors_list']))}")
    if "official" in a.rules and a.reference_price:
        parts.append(
            f"{_pct(a.sale_price, a.reference_price)}% abajo del precio oficial "
            f"({fmt_ars(a.reference_price)})"
        )
    if "median" in a.rules and d.get("median_60"):
        parts.append(
            f"{_pct(a.sale_price, int(d['median_60']))}% abajo de su precio habitual de los "
            f"últimos 60 días ({fmt_ars(int(d['median_60']))})"
        )
    if "historical_min" in a.rules:
        prev = d.get("prev_min")
        parts.append(
            "el precio más bajo en 90 días"
            + (f" (el mínimo anterior era {fmt_ars(int(prev))})" if prev else "")
        )
    return "; ".join(parts) or "precio en oferta"


def format_group(
    alerts: list[AlertRow],
    *,
    stores: StoresConfig,
    promos: BankPromosConfig,
    today: date,
    test: bool = False,
) -> str:
    """Un mensaje por modelo. Las alertas del mismo código, precio y tiendas en distintos talles
    van juntas ("US 10.5 / 11")."""
    alerts = sorted(alerts, key=lambda a: (a.sale_price, a.style_code, float(a.size_us)))
    best = alerts[0]
    offers: dict[tuple[str, int, tuple[str, ...]], list[AlertRow]] = {}
    for a in alerts:
        offers.setdefault(_same_offer(a), []).append(a)
    where = " / ".join(_store_name(stores, s["store"]) for s in best.stores)
    head = (
        f"🏷️ {_short(best.model_name)} · {_sizes(alerts)} · {fmt_ars(best.sale_price)} "
        f"(-{_pct(best.sale_price, best.list_price)}%) en "
        f"{_color_head(best.color_name, best.style_code)} · {where}"
    )
    lines = [("[PRUEBA] " if test else "") + head]
    all_sizes = _sizes(alerts)
    for group in offers.values():
        a = group[0]
        size = _sizes(group)
        labels = sorted({s.get("size_raw", "") for x in group for s in x.stores})
        if labels and labels != sorted({x.size_us for x in group}):
            size += f" (etiqueta {' / '.join(labels)})"
        lines.append("")
        lines.append(
            f"• {a.style_code} · {a.color_name or 'sin color'}"
            + ("" if size == all_sizes else f" · {size}")
        )
        lines.append(
            f"  {fmt_ars(a.sale_price)} (lista {fmt_ars(a.list_price)}, "
            f"-{_pct(a.sale_price, a.list_price)}%)"
        )
        lines.append(f"  Por qué: {why(a)}")
        official_only = all(s.get("kind") == "official_brand" for s in a.stores)
        if a.reference_price is not None and not official_only:
            src = REF_SOURCES.get(a.reference_source or "", a.reference_source or "?")
            age = a.details.get("reference_age_days")
            when = "" if age is None else (", hoy" if age == 0 else f", hace {age} d")
            lines.append(f"  Oficial: {fmt_ars(a.reference_price)} ({src}{when})")
        mins = [int(x.details["min_90"]) for x in group if x.details.get("min_90") is not None]
        firsts = [x.details["first_ts"] for x in group if x.details.get("first_ts")]
        hist = max((float(x.details.get("history_days", 0)) for x in group), default=0)
        since = min(
            datetime.fromisoformat(st["since"]) for x in group for st in x.stores if st.get("since")
        )
        first_data = all(st.get("since_first") for x in group for st in x.stores)
        since_txt = f"a este precio desde el {_day(since)}" + (
            " (primer dato)" if first_data else ""
        )
        if mins and hist >= 90:
            lines.append(f"  Mín. 90 d: {fmt_ars(min(mins))} · {since_txt}")
        elif mins and firsts:
            first = _day(min(datetime.fromisoformat(f) for f in firsts))
            lines.append(f"  Mín. desde {first}: {fmt_ars(min(mins))} · {since_txt}")
        else:
            lines.append(f"  {since_txt[0].upper()}{since_txt[1:]}")
        for f in sorted({f for x in group for f in x.flags}):
            if f == "inflated":
                lines.append("  ⚠️ Descuento inflado: la lista subió en los 14 días previos")
            elif f.startswith("generation:"):
                lines.append(f"  ↘ Bajando desde que salió el {_short(f.split(':', 1)[1])}")
        for s in a.stores:
            eff = best_effective(promos, s["store"], a.sale_price, today)
            if eff is not None:
                lines.append(f"  💳 {_store_name(stores, s['store'])}: {eff.describe()}")
        many = len(a.stores) > 1
        for s in a.stores:
            prefix = f"{_store_name(stores, s['store'])}: " if many else ""
            lines.append(f"  {prefix}{s['url']}")
    return "\n".join(lines)


def by_model(alerts: list[AlertRow]) -> list[list[AlertRow]]:
    groups: dict[str, list[AlertRow]] = defaultdict(list)
    for a in alerts:
        groups[a.model_name].append(a)
    return [g for _, g in sorted(groups.items())]


def messages(
    alerts: list[AlertRow],
    *,
    stores: StoresConfig,
    promos: BankPromosConfig,
    today: date,
    test: bool = False,
) -> list[str]:
    return [
        format_group(g, stores=stores, promos=promos, today=today, test=test)
        for g in by_model(alerts)
    ]
