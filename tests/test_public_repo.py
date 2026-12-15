"""El repo es público: fixtures limpios y nada personal en los archivos versionados."""

from __future__ import annotations

import gzip
import re
import subprocess
from pathlib import Path

import pytest

from scripts.scrub_fixtures import scrub_text

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = sorted(p for p in (ROOT / "tests" / "fixtures").rglob("*") if p.is_file())


def _text(path: Path) -> str:
    data = path.read_bytes()
    return (gzip.decompress(data) if path.suffix == ".gz" else data).decode("utf-8", "replace")


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: str(p.relative_to(ROOT / "tests")))
def test_fixture_is_scrubbed(path: Path) -> None:
    text = _text(path)
    assert scrub_text(text) == text, "correr: python3 scripts/scrub_fixtures.py"


def test_no_personal_data_in_tracked_files() -> None:
    files = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    pattern = re.compile(r"@gmail\.com|/Users/(?!x/)[a-z]", re.IGNORECASE)
    hits = []
    for name in files:
        path = ROOT / name
        if path.suffix == ".gz" or not path.is_file() or name == "uv.lock":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        hits += [f"{name}: {m.group(0)}" for m in pattern.finditer(text)]
    assert hits == []
