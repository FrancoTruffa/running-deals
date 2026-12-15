"""Interfaz de collectors. Solo extraen y normalizan: nada de lógica de negocio ni storage."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from running_deals.config import TrackedModel
from running_deals.domain import CollectorReport, Listing, PriceSnapshot

# (label, cuerpo crudo) -> raw_ref. Lo provee el runner (bronze).
RawSink = Callable[[str, str], str]


class CollectorError(Exception):
    """Error de la tienda que no es un bloqueo (estructura inesperada, robots, etc.)."""


class Collector(Protocol):
    store: str
    report: CollectorReport

    async def discover(self, model: TrackedModel) -> list[Listing]: ...
    async def snapshot(self, listing: Listing) -> list[PriceSnapshot]: ...
