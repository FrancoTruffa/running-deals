"""Módulo de talles: normaliza el talle de cada tienda a US de hombre (`size_us`).

Regla general: si no hay certeza, `size_us = None`, y ese snapshot no participa de las alertas.
Las tablas oficiales viven en config/size_charts.yaml (ver docs/sizing.md).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from running_deals.config import (
    Brand,
    BrandTarget,
    ReferenceFit,
    SizeChart,
    SizeChartsConfig,
    VtexOptions,
)
from running_deals.domain import SizeInfo, SizeSystem, fmt_size

_NUM = r"\d{1,2}(?:[.,]5)?"
_UNISEX_RE = re.compile(rf"^H\s*({_NUM})\s*/\s*M\s*{_NUM}$", re.I)
_PLAIN_RE = re.compile(rf"^({_NUM})$")
_REFID_SUFFIX_RE = re.compile(r"\s-\s(\d{2,3})$")


def parse_number(label: str) -> Decimal | None:
    """'43,5' / '9.5' -> Decimal. None si no es un número de talle."""
    s = label.strip().replace(",", ".")
    if not _PLAIN_RE.match(s):
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def ar_to_us(chart: SizeChart, ar_label: str) -> Decimal | None:
    """Busca la etiqueta AR en una tabla (acepta celdas como '42/42.5')."""
    ar = parse_number(ar_label)
    if ar is None:
        return None
    for row in chart.rows:
        if any(parse_number(a) == ar for a in row.ar):
            return Decimal(row.us)
    return None


def refid_suffix_us(ref_id: str | None) -> Decimal | None:
    """'HF7357900 - 100' -> 10.0 (heurística de Newsport: sufijo = US x 10)."""
    if not ref_id:
        return None
    m = _REFID_SUFFIX_RE.search(ref_id.strip())
    if not m:
        return None
    return Decimal(m.group(1)) / 10


@dataclass(frozen=True)
class NikeProposal:
    foot_length_cm: Decimal
    source_chart: str
    sizes_us: list[str]
    exact: bool


class SizeNormalizer:
    def __init__(
        self, charts: SizeChartsConfig, targets: Mapping[Brand, BrandTarget] | None = None
    ) -> None:
        self.charts = charts
        # marcas con match="label" (adidas): comparación directa de etiqueta, sin tablas
        self.label_targets: dict[str, BrandTarget] = {
            b: t for b, t in (targets or {}).items() if t.match == "label"
        }

    # ---------- VTEX ----------

    def vtex(
        self,
        opts: VtexOptions,
        *,
        brand: str | None,
        label: str,
        ref_id: str | None,
        mens: bool = True,
    ) -> SizeInfo:
        """`mens`: el producto es de hombre o unisex. En productos de mujer el sufijo del RefId
        es el US de mujer (verificado en Newsport), así que la heurística no aplica."""
        raw = label.strip()
        target = self.label_targets.get((brand or "").lower())
        if target is not None:
            return self.label_match(raw, opts.size_system, target, mens=mens)
        if opts.size_system is SizeSystem.US:
            us = self._us_label(raw)
            issue = None if us is not None else f"talle US no reconocido: {raw!r}"
            return SizeInfo(raw, SizeSystem.US, us, issue)
        if opts.size_system is SizeSystem.AR:
            use = opts.refid_size_heuristic and mens
            us = self._ar_via_refid(brand, raw, ref_id) if use else None
            return SizeInfo(raw, SizeSystem.AR, us)
        return SizeInfo(raw, opts.size_system, None)

    def sfcc(
        self,
        *,
        brand: str | None,
        label: str,
        tooltip: Mapping[str, str],
        mens: bool = True,
        system: SizeSystem = SizeSystem.AR,
    ) -> SizeInfo:
        """Dabra: `label` = AR de `data-attr-value`; `tooltip` = US/UK/EU/CM de ese talle.

        - adidas: match directo de etiqueta sobre el AR. Si el AR coincide pero el tooltip del
          talle dice otro US/UK que la etiqueta del usuario, es ambiguo: NULL + reporte.
        - Nike: el US que muestra el tooltip de cada talle. Sin US claro: NULL + reporte.
        """
        raw = label.strip()
        b = (brand or "").lower()
        target = self.label_targets.get(b)
        if target is not None:
            info = self.label_match(raw, system, target, mens=mens)
            if info.size_us is None:
                return info
            clash = [
                f"{k} {tooltip[k]}"
                for k in ("US", "UK")
                if k in tooltip
                and target.labels_for(k)
                and parse_number(tooltip[k]) not in {parse_number(x) for x in target.labels_for(k)}
            ]
            if clash:
                issue = f"{system.value} {raw} coincide pero el tooltip dice {', '.join(clash)}"
                return SizeInfo(raw, system, None, issue)
            return info
        if b == "nike":
            if not mens:
                return SizeInfo(raw, system, None, f"talle de mujer, no comparable: {raw!r}")
            us = parse_number(tooltip.get("US", ""))
            if us is None:
                shown = tooltip.get("US")
                issue = f"{system.value} {raw!r} sin equivalencia US clara (tooltip: {shown!r})"
                return SizeInfo(raw, system, None, issue)
            return SizeInfo(raw, system, us)
        return SizeInfo(raw, system, None)

    @staticmethod
    def label_match(
        raw: str, system: SizeSystem, target: BrandTarget, *, mens: bool = True
    ) -> SizeInfo:
        """Match directo contra la etiqueta del usuario en el sistema de la tienda.

        Coincide -> size_us = el US de la etiqueta. Otro número simple -> NULL (no hace falta
        convertirlo). Formato no comparable (fracciones, combinados, mujer, texto) -> NULL + issue.
        """
        if not mens:
            return SizeInfo(raw, system, None, f"talle de mujer, no comparable: {raw!r}")
        value = parse_number(raw)
        if value is None:
            return SizeInfo(raw, system, None, f"formato no comparable ({system.value}): {raw!r}")
        mine = {parse_number(x) for x in target.labels_for(system.value)}
        if value in mine:
            return SizeInfo(raw, system, Decimal(target.us[0]))
        return SizeInfo(raw, system, None)

    @staticmethod
    def _us_label(raw: str) -> Decimal | None:
        """'9.5' -> 9.5; 'H 9 / M 10.5' -> 9 (se toma el talle de hombre)."""
        m = _UNISEX_RE.match(raw)
        if m:
            return parse_number(m.group(1))
        return parse_number(raw)

    def _ar_via_refid(self, brand: str | None, ar_label: str, ref_id: str | None) -> Decimal | None:
        """Heurística Newsport: solo si está habilitada por marca y coincide con la tabla AR."""
        b = (brand or "").lower()
        flag = self.charts.newsport_refid_heuristic.get(b)  # type: ignore[call-overload]
        if flag is None or not flag.enabled or not flag.validated_against:
            return None
        us = refid_suffix_us(ref_id)
        if us is None:
            return None
        expected = ar_to_us(self.charts.charts[flag.validated_against], ar_label)
        # Doble chequeo en runtime: si sufijo y tabla oficial no coinciden, no hay certeza.
        return us if expected == us else None

    # ---------- Talles objetivo de Nike ----------

    def reference_foot_length(self, fit: ReferenceFit) -> tuple[Decimal, str]:
        """Largo de pie del talle de referencia, según la tabla de su marca (US)."""
        us = Decimal(fit.labels["us"])
        for name, chart in self.charts.charts.items():
            if chart.brand != fit.brand:
                continue
            for row in chart.rows:
                if row.foot_length_cm and Decimal(row.us) == us:
                    return Decimal(row.foot_length_cm), name
        raise LookupError(f"sin largo de pie para {fit.brand} US {us}")

    def nike_sizes_for_foot(
        self, foot_cm: Decimal, chart_name: str = "nike_global"
    ) -> NikeProposal:
        """Talle(s) US de Nike para un largo de pie. Si cae entre dos talles, devuelve los dos."""
        rows = [
            (Decimal(r.us), Decimal(r.foot_length_cm))
            for r in self.charts.charts[chart_name].rows
            if r.foot_length_cm
        ]
        rows.sort(key=lambda t: t[1])
        for us, cm in rows:
            if cm == foot_cm:
                return NikeProposal(foot_cm, chart_name, [_fmt(us)], exact=True)
        below = [us for us, cm in rows if cm < foot_cm]
        above = [us for us, cm in rows if cm > foot_cm]
        sizes = ([_fmt(below[-1])] if below else []) + ([_fmt(above[0])] if above else [])
        return NikeProposal(foot_cm, chart_name, sizes, exact=False)


def _fmt(d: Decimal) -> str:
    return fmt_size(d) or ""
