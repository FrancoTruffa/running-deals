"""Variables de entorno y `.env` (sin dependencias).

El `.env` vive en la raíz del repo y nunca se commitea. `RD_ENV_FILE` apunta a otro archivo (el
LaunchAgent de Nike usa `~/.running-deals/.env`, fuera de cualquier checkout). Las variables que ya
existen en el entorno (por ejemplo, GitHub Secrets en Actions) tienen prioridad sobre el archivo.
"""

from __future__ import annotations

import os
from pathlib import Path

from running_deals.config import ROOT

ENV_FILE = ROOT / ".env"


def parse_dotenv(text: str) -> dict[str, str]:
    """`CLAVE=valor` por línea; ignora vacías y comentarios; saca comillas simples o dobles."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            out[key] = value
    return out


def load_dotenv(path: Path | None = None) -> None:
    if path is None:
        override = os.environ.get("RD_ENV_FILE")
        path = Path(override).expanduser() if override else ENV_FILE
    if not path.exists():
        return
    for key, value in parse_dotenv(path.read_text(encoding="utf-8")).items():
        if value and not os.environ.get(key):
            os.environ[key] = value


def in_github_actions() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"
