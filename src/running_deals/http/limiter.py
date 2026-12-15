"""Limitador por dominio: nunca dos requests a la vez y un intervalo mínimo + jitter entre ellos."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager


class DomainLimiter:
    def __init__(
        self,
        min_interval_s: float,
        jitter_s: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = asyncio.sleep,
        rand: Callable[[], float] = random.random,
    ) -> None:
        self.min_interval_s = min_interval_s
        self.jitter_s = jitter_s
        self._clock = clock
        self._sleep = sleep
        self._rand = rand
        self._locks: dict[str, asyncio.Lock] = {}
        self._last: dict[str, float] = {}

    @asynccontextmanager
    async def slot(self, domain: str) -> AsyncIterator[None]:
        lock = self._locks.setdefault(domain, asyncio.Lock())
        async with lock:
            last = self._last.get(domain)
            if last is not None:
                wait = self.min_interval_s + self._rand() * self.jitter_s - (self._clock() - last)
                if wait > 0:
                    await self._sleep(wait)  # type: ignore[misc]
            try:
                yield
            finally:
                self._last[domain] = self._clock()
