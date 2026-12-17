"""Precio efectivo con promos bancarias (`config/bank_promos.yaml`).

Solo promos de tarjetas que están en `my_cards`, vigentes ese día (fecha y día de la semana en
hora de Córdoba). Se muestra **aparte** del precio de la tienda: nunca entra en las reglas.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from running_deals.config import WEEKDAYS, BankPromo, BankPromosConfig
from running_deals.money import fmt_ars


@dataclass(frozen=True)
class Effective:
    price: int  # centavos
    promo: BankPromo

    def describe(self) -> str:
        p = self.promo
        days = "/".join(p.days) if p.days else "todos los días"
        parts = [f"{p.pct * 100:.0f} % {days}"]
        if p.cap:
            parts.append(f"tope {fmt_ars(p.cap * 100)}")
        if p.installments:
            parts.append(f"{p.installments} cuotas s/i")
        card = "" if p.card == "*" else f" {p.card}"
        return f"{fmt_ars(self.price)} con {p.bank}{card} ({', '.join(parts)})"


def _mine(promo: BankPromo, cfg: BankPromosConfig) -> bool:
    return any(
        c.bank.lower() == promo.bank.lower()
        and (promo.card == "*" or c.card == "*" or c.card.lower() == promo.card.lower())
        for c in cfg.my_cards
    )


def best_effective(cfg: BankPromosConfig, store: str, price: int, day: date) -> Effective | None:
    weekday = WEEKDAYS[day.weekday()]
    best: Effective | None = None
    for promo in cfg.promos:
        if promo.store != store or not (promo.valid_from <= day <= promo.valid_to):
            continue
        if promo.days and weekday not in promo.days:
            continue
        if not _mine(promo, cfg):
            continue
        off = round(price * promo.pct)
        if promo.cap is not None:
            off = min(off, promo.cap * 100)
        eff = Effective(price - off, promo)
        if best is None or eff.price < best.price:
            best = eff
    return best
