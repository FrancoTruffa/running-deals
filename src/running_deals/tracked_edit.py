"""Edición de config/tracked.yaml conservando comentarios y formato (ruamel.yaml)."""

from __future__ import annotations

import io
from datetime import date
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from running_deals.codes import normalize_code


def _yaml() -> YAML:
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    return yaml


def add_style_code(path: Path, model_name: str, raw_code: str, *, today: date | None = None) -> str:
    """Agrega el código al modelo y devuelve el código canónico.

    Falla si el modelo no existe, si el formato no corresponde a la marca o si el código
    ya está en otro modelo. Si ya está en este modelo, no cambia nada.
    """
    yaml = _yaml()
    doc: Any = yaml.load(path.read_text(encoding="utf-8"))

    models = doc["models"]
    target = next((m for m in models if str(m["name"]).lower() == model_name.lower()), None)
    if target is None:
        names = ", ".join(str(m["name"]) for m in models)
        raise KeyError(f"modelo no encontrado: {model_name!r}. Modelos: {names}")

    code = normalize_code(raw_code, str(target["brand"]))
    if code is None:
        raise ValueError(f"{raw_code!r} no es un código {target['brand']} válido")

    for m in models:
        codes = [normalize_code(str(c)) for c in m.get("style_codes") or []]
        if code in codes:
            if m is target:
                return code
            raise ValueError(f"{code} ya está asignado a {m['name']!r}")

    if target.get("style_codes") is None:
        target["style_codes"] = []
    seq = target["style_codes"]
    # ruamel guarda la línea en blanco que separa del modelo siguiente dentro del comentario del
    # último ítem: se pasa al ítem nuevo para que el código agregado quede pegado a la lista.
    trailing = seq.ca.items.get(len(seq) - 1) if seq else None
    seq.append(code)
    when = (today or date.today()).isoformat()
    seq.yaml_add_eol_comment(f"agregado con map-code el {when}", len(seq) - 1)
    if trailing and trailing[0] is not None and "\n\n" in trailing[0].value:
        first, rest = trailing[0].value.split("\n", 1)
        trailing[0].value = first + "\n"
        added = seq.ca.items[len(seq) - 1][0]
        added.value = added.value.rstrip("\n") + "\n" + rest
    with path.open("w", encoding="utf-8") as f:
        yaml.dump(doc, f)
    return code


BRANDS = ("adidas", "nike")


def infer_brand(name: str, codes: list[str]) -> str:
    """La marca sale del nombre ("adidas …", "Nike …") o, si no, del formato de los códigos."""
    first = name.split()[0].lower() if name.split() else ""
    if first in BRANDS:
        return first
    brands = {b for c in codes for b in BRANDS if normalize_code(c, b) is not None}
    if len(brands) == 1:
        return brands.pop()
    raise ValueError(f"no se puede deducir la marca de {name!r}: usá --brand")


def add_model(
    path: Path,
    name: str,
    *,
    brand: str,
    codes: list[str],
    search_terms: list[str],
    exclude_terms: list[str] | None = None,
    today: date | None = None,
) -> list[str]:
    """Crea el modelo en tracked.yaml (después del último de su marca) y devuelve los códigos
    canónicos. Falla si el modelo ya existe, si un código no es de la marca o si ya está en otro
    modelo (moverlo es una decisión: se hace a mano)."""
    if brand not in BRANDS:
        raise ValueError(f"marca desconocida: {brand!r} ({', '.join(BRANDS)})")
    terms = [t.strip() for t in search_terms if t.strip()]
    if not terms:
        raise ValueError("hace falta al menos un término de búsqueda (--search-terms)")
    yaml = _yaml()
    doc: Any = yaml.load(path.read_text(encoding="utf-8"))
    models = doc["models"]
    if any(str(m["name"]).lower() == name.lower() for m in models):
        raise ValueError(f"el modelo {name!r} ya existe (para sumar códigos: map-code)")

    canonical: list[str] = []
    for raw in codes:
        code = normalize_code(raw, brand)
        if code is None:
            raise ValueError(f"{raw!r} no es un código {brand} válido")
        if code not in canonical:
            canonical.append(code)
    for m in models:
        taken = {normalize_code(str(c)) for c in m.get("style_codes") or []}
        clash = [c for c in canonical if c in taken]
        if clash:
            raise ValueError(f"{', '.join(clash)} ya está en {m['name']!r}; sacalo de ahí primero")

    when = (today or date.today()).isoformat()
    entry = CommentedMap()
    entry["name"] = DoubleQuotedScalarString(name)
    entry["brand"] = brand
    entry["search_terms"] = CommentedSeq([DoubleQuotedScalarString(t) for t in terms])
    entry["search_terms"].fa.set_flow_style()
    excl = [t.strip() for t in exclude_terms or [] if t.strip()]
    if excl:
        entry["exclude_terms"] = CommentedSeq([DoubleQuotedScalarString(t) for t in excl])
        entry["exclude_terms"].fa.set_flow_style()
    seq = CommentedSeq(canonical)
    column = 8 + max((len(c) for c in canonical), default=0) + 3  # como el resto: "- JP6623   #"
    for i in range(len(canonical)):
        seq.yaml_add_eol_comment(f"agregado con add-model el {when}", i, column=column)
    entry["style_codes"] = seq

    last = max((i for i, m in enumerate(models) if m["brand"] == brand), default=len(models) - 1)
    models.insert(last + 1, entry)
    buf = io.StringIO()
    yaml.dump(doc, buf)
    path.write_text(_place_model(buf.getvalue(), name), encoding="utf-8")
    return canonical


def _place_model(text: str, name: str) -> str:
    """Retoque de formato después de insertar: ruamel deja el comentario de sección del modelo
    siguiente ("# ---- adidas ----") pegado arriba del nuevo, y las líneas en blanco entre
    modelos en el lugar equivocado. El nuevo va antes de ese comentario, con un blanco antes de
    cada modelo y nunca dos seguidos."""
    lines = text.splitlines()
    i = lines.index(f'  - name: "{name}"')
    end = i + 1
    while end < len(lines) and lines[end].startswith("    "):
        end += 1
    block = lines[i:end]
    b = i
    while b > 0 and (not lines[b - 1].strip() or lines[b - 1].startswith("  #")):
        b -= 1
    lines = lines[:b] + [""] + block + [""] + lines[b:i] + lines[end:]
    out: list[str] = []
    for line in lines:
        prev = out[-1] if out else ""
        if line.startswith("  - name:") and prev.strip() and not prev.startswith("  #"):
            out.append("")
        if not line.strip() and not (out and out[-1].strip()):
            continue
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + "\n"
