"""Edición de config/tracked.yaml conservando comentarios y formato (ruamel.yaml)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from running_deals.codes import normalize_code


def add_style_code(path: Path, model_name: str, raw_code: str, *, today: date | None = None) -> str:
    """Agrega el código al modelo y devuelve el código canónico.

    Falla si el modelo no existe, si el formato no corresponde a la marca o si el código
    ya está en otro modelo. Si ya está en este modelo, no cambia nada.
    """
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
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
