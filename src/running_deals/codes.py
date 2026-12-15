"""Normalización de códigos de artículo del fabricante.

Formatos canónicos (mayúsculas):
- Nike:   AA0000-000  (newsport los manda sin guion: HF7357900)
- adidas: AA0000
Dabra (dexter/moov/stockcenter) antepone un prefijo de marca: ADKI4780, NIHJ9198-003.
"""

from __future__ import annotations

import re

NIKE_RE = re.compile(r"^([A-Z]{2}\d{4})-?(\d{3})$")
ADIDAS_RE = re.compile(r"^[A-Z]{2}\d{4}$")
DABRA_PREFIXES = ("AD", "NI", "PU", "UA", "ON")


def normalize_code(raw: str | None, brand: str | None = None) -> str | None:
    """Devuelve el código canónico o None si no se reconoce el formato."""
    if not raw:
        return None
    code = re.sub(r"\s+", "", raw).upper()
    b = (brand or "").lower()
    if b != "adidas":
        m = NIKE_RE.match(code)
        if m:
            return f"{m.group(1)}-{m.group(2)}"
    if b != "nike" and ADIDAS_RE.match(code):
        return code
    return None


def strip_dabra_prefix(raw: str) -> tuple[str | None, str]:
    """'ADKI4780' -> ('AD', 'KI4780'). Si no hay prefijo conocido, (None, raw)."""
    code = raw.strip().upper()
    for prefix in DABRA_PREFIXES:
        rest = code[len(prefix) :]
        if code.startswith(prefix) and (NIKE_RE.match(rest) or ADIDAS_RE.match(rest)):
            return prefix, rest
    return None, code
