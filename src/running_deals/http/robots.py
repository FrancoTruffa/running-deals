"""Parser mínimo de robots.txt con soporte de comodines `*` y `$` (Google-style).

urllib.robotparser no soporta comodines, que usan Dabra y adidas. Solo se evalúa el grupo
`User-agent: *`. Gana la regla más específica (más larga); ante empate, Allow.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class _Rule:
    allow: bool
    pattern: str
    regex: re.Pattern[str]


def _compile(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    rx = "".join(".*" if ch == "*" else re.escape(ch) for ch in body)
    return re.compile(rx + ("$" if anchored else ""))


class RobotsTxt:
    def __init__(self, text: str) -> None:
        self.rules: list[_Rule] = []
        in_star = False
        prev_was_agent = False
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, value = (p.strip() for p in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                in_star = (value == "*") or (in_star and prev_was_agent)
                prev_was_agent = True
                continue
            prev_was_agent = False
            if in_star and key in ("allow", "disallow") and value:
                self.rules.append(_Rule(key == "allow", value, _compile(value)))

    def allowed(self, path: str) -> bool:
        """`path` incluye la query: '/api/x?ft=y'."""
        best: _Rule | None = None
        for rule in self.rules:
            if rule.regex.match(path) and (
                best is None
                or len(rule.pattern) > len(best.pattern)
                or (len(rule.pattern) == len(best.pattern) and rule.allow)
            ):
                best = rule
        return best is None or best.allow
