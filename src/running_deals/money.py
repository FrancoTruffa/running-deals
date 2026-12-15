"""Conversión de precios a centavos enteros. Nunca floats en la base."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation


def to_cents(value: float | int | str | Decimal) -> int:
    """Pesos -> centavos. Acepta floats de VTEX (519999.0) y strings ('499999.00', '1.234,50')."""
    if isinstance(value, float):
        dec = Decimal(repr(value))
    elif isinstance(value, str):
        s = value.strip().replace("$", "").replace(" ", "")
        if "," in s:  # formato AR: 1.234,50
            s = s.replace(".", "").replace(",", ".")
        try:
            dec = Decimal(s)
        except InvalidOperation as e:
            raise ValueError(f"precio inválido: {value!r}") from e
    else:
        dec = Decimal(value)
    if dec < 0:
        raise ValueError(f"precio negativo: {value!r}")
    return int((dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def fmt_ars(cents: int) -> str:
    """51999900 -> '$519.999'."""
    pesos = Decimal(cents) / 100
    whole = int(pesos)
    s = f"{whole:,}".replace(",", ".")
    frac = pesos - whole
    return f"${s}" if frac == 0 else f"${s},{int(frac * 100):02d}"
