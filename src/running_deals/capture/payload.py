"""Payload del userscript de adidas: whitelist estricta de datos de producto.

El userscript corre con la sesión del usuario (logueado en adidas.com.ar), así que la página puede
tener nombre, email, customer id, carrito o wishlist. Por eso:
- el script copia **solo** campos de producto a objetos nuevos (nunca el blob embebido entero, y
  del JSON-LD solo nodos Product/Offer con claves permitidas);
- acá se valida de nuevo con `extra="forbid"` en todos los niveles;
- antes de validar, `personal_data_reason` busca cualquier cosa con forma de email o claves de
  usuario/carrito: si aparece, la captura se rechaza y su payload se borra sin guardarlo en ningún
  lado (ni bronze ni debug).

Lo que va a bronze es `CapturePayload.model_dump(by_alias=True)`: el payload ya filtrado.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# dominio con TLD de letras: "paquete@1.2.83" (versiones en scripts de la página) no cuenta
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
PERSONAL_KEYS = (
    "customer",
    "user",
    "email",
    "mail",
    "account",
    "cart",
    "basket",
    "wishlist",
    "login",
    "profile",
    "address",
    "phone",
    "token",
    "session",
)

Price = str | int | float | None
Short = Field(default=None, max_length=200)


class _Forbid(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class JsonLdBrand(_Forbid):
    type_: Literal["Brand", "Organization"] | None = Field(default=None, alias="@type")
    name: str | None = Short


class JsonLdOffer(_Forbid):
    type_: Literal["Offer", "AggregateOffer"] | None = Field(default=None, alias="@type")
    price: Price = None
    lowPrice: Price = None  # noqa: N815 (nombre de schema.org)
    highPrice: Price = None  # noqa: N815
    priceCurrency: str | None = Field(default=None, max_length=3)  # noqa: N815
    availability: str | None = Short
    itemCondition: str | None = Short  # noqa: N815


class JsonLdProduct(_Forbid):
    type_: Literal["Product"] = Field(alias="@type")
    sku: str | None = Field(default=None, max_length=40)
    productID: str | None = Field(default=None, max_length=40)  # noqa: N815
    name: str | None = Short
    color: str | None = Short
    brand: JsonLdBrand | str | None = None
    offers: JsonLdOffer | list[JsonLdOffer] | None = None

    def offer_list(self) -> list[JsonLdOffer]:
        if self.offers is None:
            return []
        return self.offers if isinstance(self.offers, list) else [self.offers]


class EmbeddedSize(_Forbid):
    label: str = Field(max_length=20)
    available: bool | None = None


class EmbeddedColor(_Forbid):
    """Otro color del mismo modelo, tal como lo trae la página (otro código; sin talles)."""

    code: str = Field(pattern=r"^[A-Z]{2}\d{4}$")
    color: str | None = Field(default=None, max_length=120)
    sale_price: Price = None
    list_price: Price = None


class EmbeddedProduct(_Forbid):
    """Campos de producto elegidos del blob embebido (el resto no sale del navegador)."""

    code: str | None = Field(default=None, max_length=40)
    name: str | None = Short
    color: str | None = Field(default=None, max_length=120)
    sale_price: Price = None
    list_price: Price = None
    currency: str | None = Field(default=None, max_length=3)
    gender: str | None = Field(default=None, max_length=20)
    sizes: list[EmbeddedSize] = Field(default_factory=list, max_length=60)
    colors: list[EmbeddedColor] = Field(default_factory=list, max_length=20)


class DomSize(_Forbid):
    label: str = Field(max_length=20)
    disabled: bool = False


class DomData(_Forbid):
    """Lo visible: precios como texto y botones de talle."""

    sale_text: str | None = Field(default=None, max_length=60)
    list_text: str | None = Field(default=None, max_length=60)
    sizes: list[DomSize] = Field(default_factory=list, max_length=60)


class CapturePayload(_Forbid):
    url: str = Field(max_length=300)
    style_code: str = Field(max_length=10)
    title: str | None = Field(default=None, max_length=300)
    script_version: str = Field(max_length=20)
    captured_at: str | None = Field(default=None, max_length=40)  # reloj del navegador, informativo
    jsonld: list[JsonLdProduct] = Field(default_factory=list, max_length=5)
    embedded: EmbeddedProduct | None = None
    dom: DomData = Field(default_factory=DomData)

    def filtered(self) -> dict[str, Any]:
        """Lo único que se guarda en bronze."""
        return self.model_dump(by_alias=True, exclude_none=True)


def personal_data_reason(obj: Any, path: str = "$") -> str | None:
    """Primer rastro de datos personales en el payload crudo, o None.

    El motivo nombra el lugar y el tipo, **nunca el valor** (no se loguea ni se guarda el dato).
    """
    if isinstance(obj, dict):
        for key, value in obj.items():
            low = str(key).lower()
            for bad in PERSONAL_KEYS:
                if bad in low:
                    return f"clave personal {bad!r} en {path}"
            found = personal_data_reason(value, f"{path}.{key}")
            if found:
                return found
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            found = personal_data_reason(value, f"{path}[{i}]")
            if found:
                return found
    elif isinstance(obj, str) and EMAIL_RE.search(obj):
        return f"algo con forma de email en {path}"
    return None
