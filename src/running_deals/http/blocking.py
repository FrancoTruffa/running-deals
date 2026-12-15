"""Detección de bloqueos anti-bot.

Por status Y por contenido: Akamai devuelve 200 con la página de error.
"""

from __future__ import annotations

BLOCK_STATUSES = frozenset({403, 429})

BLOCK_MARKERS = (
    "attention required! | cloudflare",
    "just a moment...",
    "verify you are human",
    "verifica que eres humano",
    "cf-chl-",
    "unable to give you access to our site",
    "reference error:",
    "px-captcha",
)


class BlockedError(Exception):
    """La tienda bloqueó o mostró un desafío. La corrida queda `blocked` y no se reintenta."""


def block_reason(
    status: int | None, body: str | None, content_type: str | None = None
) -> str | None:
    """Motivo del bloqueo o None (para respuestas que deberían ser JSON o HTML de la tienda)."""
    if status in BLOCK_STATUSES:
        return f"status {status}"
    low = (body or "")[:200_000].lower()
    for marker in BLOCK_MARKERS:
        if marker in low:
            return f"marcador {marker!r}"
    return None


def expect_json(status: int, body: str, content_type: str | None) -> None:
    """Para endpoints JSON: un HTML (o cualquier no-JSON) en lugar de JSON se trata como bloqueo."""
    reason = block_reason(status, body, content_type)
    if reason:
        raise BlockedError(reason)
    if "json" not in (content_type or "").lower():
        raise BlockedError(f"se esperaba JSON y llegó {content_type!r}")


def expect_html(status: int, body: str, content_type: str | None) -> None:
    """Para páginas HTML: bloqueo por status/contenido, o algo que no es HTML."""
    reason = block_reason(status, body, content_type)
    if reason:
        raise BlockedError(reason)
    if "html" not in (content_type or "").lower():
        raise BlockedError(f"se esperaba HTML y llegó {content_type!r}")
