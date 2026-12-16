"""Bronze: payload crudo de cada respuesta en data/raw/{store}/{YYYY-MM-DD}/*.{json,html}.gz.

El crudo **nunca entra a la base**: `price_snapshots.raw_ref` guarda solo dónde quedó y su hash.
- Local: `file:{store}/{día}/{archivo}#sha256:{16 hex}` (relativo a data/raw).
- GitHub Actions: `gha:{run_id}/{store}/…#sha256:…`. El workflow sube data/raw como artifact con
  retención de 7 días.
Si falla el parseo, el último crudo de esa tienda se copia a data/debug/ (artifact de 30 días)
junto con el motivo.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path


def default_ref_prefix() -> str:
    run_id = os.environ.get("GITHUB_RUN_ID")
    if os.environ.get("GITHUB_ACTIONS") == "true" and run_id:
        return f"gha:{run_id}/"
    return "file:"


class RawStore:
    def __init__(
        self, root: Path, *, debug_root: Path | None = None, ref_prefix: str | None = None
    ) -> None:
        self.root = root
        self.debug_root = debug_root or root.parent / "debug"
        self.ref_prefix = default_ref_prefix() if ref_prefix is None else ref_prefix
        self._last: dict[str, Path] = {}
        self.debug_saved: list[Path] = []

    def save(self, store: str, run_id: int, seq: int, label: str, body: str, ts: datetime) -> str:
        """Guarda el cuerpo y devuelve la referencia (va en price_snapshots.raw_ref)."""
        day = ts.astimezone(UTC).strftime("%Y-%m-%d")
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", label)[:80].strip("_")
        ext = "html" if body.lstrip()[:1] == "<" else "json"
        rel = Path(store) / day / f"run{run_id:06d}_{seq:03d}_{safe}.{ext}.gz"
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        data = body.encode("utf-8")
        path.write_bytes(gzip.compress(data, mtime=0))
        self._last[store] = path
        digest = hashlib.sha256(data).hexdigest()[:16]
        return f"{self.ref_prefix}{rel.as_posix()}#sha256:{digest}"

    def save_debug(self, store: str, name: str, body: str, reason: str, ts: datetime) -> Path:
        """Guarda directo en data/debug/ (p. ej. una captura manual que no se pudo procesar)."""
        day = ts.astimezone(UTC).strftime("%Y-%m-%d")
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80].strip("_")
        dst = self.debug_root / store / day / f"{safe}.json.gz"
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(gzip.compress(body.encode("utf-8"), mtime=0))
        dst.with_name(dst.name + ".error.txt").write_text(reason + "\n", encoding="utf-8")
        self.debug_saved.append(dst)
        return dst

    def keep_for_debug(self, store: str, reason: str) -> Path | None:
        """Copia a data/debug/ el último crudo de la tienda (el que no se pudo parsear)."""
        src = self._last.get(store)
        if src is None or not src.exists():
            return None
        dst = self.debug_root / src.relative_to(self.root)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        dst.with_name(dst.name + ".error.txt").write_text(reason + "\n", encoding="utf-8")
        self.debug_saved.append(dst)
        return dst
