"""Limpia datos de sesión y de red de los fixtures antes de publicarlos (idempotente, stdlib).

- IP del cliente en la página de bloqueo de Cloudflare -> 203.0.113.1 (rango de documentación).
- "Reference" de Akamai -> valor neutro.
- csrf_token / data-token de SFCC y el ID anónimo de analytics (`"email":"…"`) -> REDACTED.

Uso: python3 scripts/scrub_fixtures.py [raíz]   (por defecto tests/fixtures; imprime lo que cambió)
"""

from __future__ import annotations

import gzip
import re
import sys
from pathlib import Path

RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r'(cf-footer-ip">)[0-9A-Fa-f.:]+'), r"\g<1>203.0.113.1"),
    (re.compile(r"(Reference Error:\s*)[\w.]+"), r"\g<1>0.00000000.0000000000.0000000"),
    (re.compile(r'("reference_code":\s*")[\w.]+(")'), r"\g<1>0.00000000.0000000000.0000000\g<2>"),
    (re.compile(r'(data-token=")[^"]*(")'), r"\g<1>REDACTED\g<2>"),
    (re.compile(r'(name="csrf_token"[^>]*?value=")[^"]*(")'), r"\g<1>REDACTED\g<2>"),
    (re.compile(r'("setUserInfo",\{"email":")[^"]*(")'), r"\g<1>REDACTED\g<2>"),
    (re.compile(r"(%22email%22%3A%22)[^%]*(%22)"), r"\g<1>REDACTED\g<2>"),
]


def scrub_text(text: str) -> str:
    for pattern, repl in RULES:
        text = pattern.sub(repl, text)
    return text


def scrub_file(path: Path) -> bool:
    raw = path.read_bytes()
    gz = path.suffix == ".gz"
    data = gzip.decompress(raw) if gz else raw
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    new = scrub_text(text)
    if new == text:
        return False
    out = new.encode("utf-8")
    path.write_bytes(gzip.compress(out, mtime=0) if gz else out)
    return True


def main(root: Path) -> int:
    changed = [p for p in sorted(root.rglob("*")) if p.is_file() and scrub_file(p)]
    for p in changed:
        print(f"limpiado: {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path("tests/fixtures")))
