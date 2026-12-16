"""Arma userscripts/adidas-capture.user.js = header + extract.js + main.js (envuelto en un IIFE).

    uv run python scripts/build_userscript.py           # escribe el archivo
    uv run python scripts/build_userscript.py --check   # falla si el generado está desactualizado

El generado se commitea (es lo que instalás en Tampermonkey); un test verifica que esté al día.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "userscripts" / "src"
OUT = ROOT / "userscripts" / "adidas-capture.user.js"


def build() -> str:
    header = (SRC / "header.js").read_text(encoding="utf-8").rstrip() + "\n"
    extract = (SRC / "extract.js").read_text(encoding="utf-8").rstrip()
    main = (SRC / "main.js").read_text(encoding="utf-8").rstrip()
    return f'{header}\n(function () {{\n"use strict";\n\n{extract}\n\n{main}\n}})();\n'


def main(argv: list[str]) -> int:
    text = build()
    if "--check" in argv:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != text:
            print(f"{OUT.relative_to(ROOT)} desactualizado: corré scripts/build_userscript.py")
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"escrito {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
