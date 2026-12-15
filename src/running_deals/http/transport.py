"""Transportes para pedir JSON a una tienda: httpx directo o fetch() dentro de un Chrome real.

Ambos comparten la misma política (BaseTransport.get_json):
- robots.txt se lee una vez por sesión y se respeta (path prohibido -> RobotsDisallowedError);
- limitador por dominio (sin concurrencia, intervalo mínimo + jitter);
- reintentos (máx. `max_retries`) solo ante timeout o 5xx, con backoff; nunca ante bloqueo;
- detección de bloqueo por status y por contenido.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlparse

import httpx
import structlog

from running_deals.http.blocking import BlockedError, block_reason, expect_html, expect_json
from running_deals.http.limiter import DomainLimiter
from running_deals.http.robots import RobotsTxt

log = structlog.get_logger()

USER_AGENT = "running-deals/0.1 (seguimiento personal de precios, baja frecuencia)"


class RobotsDisallowedError(Exception):
    pass


class TransientError(Exception):
    """Timeout o 5xx: se puede reintentar."""


@dataclass(frozen=True)
class RawResponse:
    status: int
    content_type: str | None
    text: str


FORBIDDEN_PATH = "demandware.store"


@dataclass(frozen=True)
class TextResult:
    status: int
    text: str
    path: str


@dataclass(frozen=True)
class JsonResult:
    data: Any
    text: str  # cuerpo crudo, para bronze
    path: str


class BaseTransport(ABC):
    def __init__(
        self,
        base_url: str,
        limiter: DomainLimiter,
        *,
        timeout_s: float = 30.0,
        max_retries: int = 2,
        backoff_s: float = 2.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.domain = urlparse(self.base_url).netloc
        self.limiter = limiter
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.backoff_s = backoff_s
        self.robots: RobotsTxt | None = None
        self.requests_made = 0

    async def __aenter__(self) -> Self:
        try:
            await self.open()
        except BaseException:
            await self.close()  # p. ej. bloqueo en la home: no dejar el navegador abierto
            raise
        return self

    async def __aexit__(
        self, et: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.close()

    async def open(self) -> None:  # noqa: B027 - hook opcional
        pass

    async def close(self) -> None:  # noqa: B027 - hook opcional
        pass

    @abstractmethod
    async def _raw_get(self, path: str) -> RawResponse: ...

    async def _limited_get(self, path: str) -> RawResponse:
        async with self.limiter.slot(self.domain):
            self.requests_made += 1
            resp = await self._raw_get(path)
            log.debug("GET", domain=self.domain, path=path, status=resp.status)
            return resp

    async def ensure_robots(self) -> RobotsTxt:
        if self.robots is None:
            resp = await self._limited_get("/robots.txt")
            reason = block_reason(resp.status, resp.text, resp.content_type)
            if reason:
                raise BlockedError(f"robots.txt: {reason}")
            if resp.status != 200:
                raise RobotsDisallowedError(
                    f"robots.txt devolvió {resp.status}: no sigo sin leerlo"
                )
            self.robots = RobotsTxt(resp.text)
        return self.robots

    async def _checked_get(self, path: str) -> RawResponse:
        """Robots + limitador + reintentos (solo timeout/5xx). No interpreta el cuerpo."""
        if FORBIDDEN_PATH in path.lower():
            # Defensa adicional: SFCC expone sus AJAX en demandware.store y Dabra lo prohíbe.
            raise RobotsDisallowedError(f"path con {FORBIDDEN_PATH} (nunca se usa): {path}")
        robots = await self.ensure_robots()
        if not robots.allowed(path):
            raise RobotsDisallowedError(f"robots.txt prohíbe {path}")
        attempt = 0
        while True:
            try:
                resp = await self._limited_get(path)
                if resp.status >= 500:
                    raise TransientError(f"status {resp.status}")
                return resp
            except TransientError as e:
                attempt += 1
                if attempt > self.max_retries:
                    raise
                wait = self.backoff_s * 2 ** (attempt - 1)
                log.warning("reintento", domain=self.domain, path=path, error=str(e), wait_s=wait)
                await asyncio.sleep(wait)

    def _status_error(self, path: str, status: int) -> httpx.HTTPStatusError:
        return httpx.HTTPStatusError(
            f"status {status} en {path}",
            request=httpx.Request("GET", self.base_url + path),
            response=httpx.Response(status),
        )

    async def get_json(self, path: str) -> JsonResult:
        resp = await self._checked_get(path)
        expect_json(resp.status, resp.text, resp.content_type)
        if resp.status != 200:
            raise self._status_error(path, resp.status)
        return JsonResult(json.loads(resp.text), resp.text, path)

    async def get_text(self, path: str, *, allow_404: bool = False) -> TextResult:
        """HTML de la tienda. Bloqueo por status o contenido -> BlockedError.
        `allow_404`: una PDP que ya no existe no es un error de la corrida."""
        resp = await self._checked_get(path)
        expect_html(resp.status, resp.text, resp.content_type)
        if resp.status == 404 and allow_404:
            return TextResult(404, resp.text, path)
        if resp.status != 200:
            raise self._status_error(path, resp.status)
        return TextResult(200, resp.text, path)


class HttpxTransport(BaseTransport):
    _client: httpx.AsyncClient | None = None

    async def open(self) -> None:
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout_s,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/html;q=0.9, */*;q=0.5",
            },
            follow_redirects=True,
        )

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    async def _raw_get(self, path: str) -> RawResponse:
        assert self._client is not None, "usar como async context manager"
        try:
            r = await self._client.get(path)
        except httpx.TimeoutException as e:
            raise TransientError(f"timeout: {e}") from e
        return RawResponse(r.status_code, r.headers.get("content-type"), r.text)


_FETCH_JS = """
async ([url, timeoutMs]) => {
  const r = await fetch(url, {credentials: 'include', signal: AbortSignal.timeout(timeoutMs)});
  return {status: r.status, ctype: r.headers.get('content-type'), body: await r.text()};
}
"""


class PlaywrightTransport(BaseTransport):
    """Un único Chrome por corrida (perfil temporal), sin stealth ni cambios de user agent.

    Abre la home una vez y después pide la API con fetch() desde la página.
    Cualquier desafío de Cloudflare -> BlockedError (no se intenta resolver).
    """

    def __init__(self, *args: Any, headless: bool = True, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.headless = headless
        self._pw: Any = None
        self._ctx: Any = None
        self._page: Any = None
        self._profile: str | None = None

    async def open(self) -> None:
        from playwright.async_api import async_playwright

        self._profile = tempfile.mkdtemp(prefix="rd-chrome-")
        self._pw = await async_playwright().start()
        self._ctx = await self._pw.chromium.launch_persistent_context(
            self._profile,
            channel="chrome",
            headless=self.headless,
            locale="es-AR",
            timezone_id="America/Argentina/Cordoba",
        )
        self._page = self._ctx.pages[0] if self._ctx.pages else await self._ctx.new_page()
        async with self.limiter.slot(self.domain):
            self.requests_made += 1
            resp = await self._page.goto(
                self.base_url + "/", wait_until="domcontentloaded", timeout=self.timeout_s * 1000
            )
        await asyncio.sleep(2)  # dejar que termine de cargar lo que dispare la home
        html = await self._page.content()
        title = await self._page.title()
        reason = block_reason(resp.status if resp else None, f"{title}\n{html}")
        if reason:
            raise BlockedError(f"home: {reason}")

    async def close(self) -> None:
        try:
            if self._ctx is not None:
                await asyncio.wait_for(self._ctx.close(), timeout=20)
            if self._pw is not None:
                await self._pw.stop()
        finally:
            if self._profile:
                shutil.rmtree(self._profile, ignore_errors=True)
            self._ctx = self._pw = self._page = None

    async def _raw_get(self, path: str) -> RawResponse:
        assert self._page is not None, "usar como async context manager"
        try:
            res = await self._page.evaluate(
                _FETCH_JS, [self.base_url + path, int(self.timeout_s * 1000)]
            )
        except Exception as e:  # timeout del AbortSignal o error de red dentro de la página
            if "timeout" in str(e).lower() or "abort" in str(e).lower():
                raise TransientError(str(e)) from e
            raise
        return RawResponse(int(res["status"]), res.get("ctype"), str(res["body"]))
