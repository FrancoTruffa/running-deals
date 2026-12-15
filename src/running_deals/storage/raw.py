"""Bronze: payload crudo de cada respuesta en data/raw/{store}/{YYYY-MM-DD}/*.{json,html}.gz."""

from __future__ import annotations

import gzip
import re
from datetime import UTC, datetime
from pathlib import Path


class RawStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def save(self, store: str, run_id: int, seq: int, label: str, body: str, ts: datetime) -> str:
        """Guarda el cuerpo y devuelve el path relativo a `root` (va en price_snapshots.raw_ref)."""
        day = ts.astimezone(UTC).strftime("%Y-%m-%d")
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", label)[:80].strip("_")
        ext = "html" if body.lstrip()[:1] == "<" else "json"
        rel = Path(store) / day / f"run{run_id:06d}_{seq:03d}_{safe}.{ext}.gz"
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(body.encode("utf-8"), mtime=0))
        return rel.as_posix()
