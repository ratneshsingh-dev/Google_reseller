"""Cost estimate for a Google Workspace subscription.

Google's Reseller API says nothing about prices, so the partner supplies its own price list
(settings.report_price_table). A price is per seat: per month for FLEXIBLE and ANNUAL_MONTHLY_PAY,
per year for ANNUAL_YEARLY_PAY. An entry under "*" is the fallback for SKUs without their own.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, Optional

MONTHLY_PLANS = ("FLEXIBLE", "ANNUAL_MONTHLY_PAY")
ANNUAL_PLANS = ("ANNUAL_MONTHLY_PAY", "ANNUAL_YEARLY_PAY")


def normalise_plan(plan_name: str) -> str:
    """Google still reports commitment plans as plain "ANNUAL"; on this account those are the
    monthly-pay commitment, so they are priced as ANNUAL_MONTHLY_PAY."""
    name = (plan_name or "").upper()
    return "ANNUAL_MONTHLY_PAY" if name == "ANNUAL" else name


@dataclass(frozen=True)
class Cost:
    price_per_seat: float
    monthly: float          # what the subscription costs per month
    annualised: float       # twelve months of it
    term: Optional[float]   # the whole commitment for annual plans; None for open-ended FLEXIBLE


class PriceBook:
    def __init__(self, table: Dict[str, Dict[str, float]], currency: str = "USD") -> None:
        self.table = table
        self.currency = currency

    @classmethod
    def from_settings(cls, settings: Any) -> "PriceBook":
        try:
            raw = json.loads(settings.report_price_table or "{}")
        except (json.JSONDecodeError, TypeError):
            raw = {}
        table: Dict[str, Dict[str, float]] = {}
        if isinstance(raw, dict):
            for sku, plans in raw.items():
                if isinstance(plans, dict):
                    table[str(sku)] = {
                        str(p).upper(): float(v) for p, v in plans.items()
                        if isinstance(v, (int, float)) and v >= 0
                    }
        return cls(table, settings.report_currency)

    def price_for(self, sku_id: str, plan: str) -> Optional[float]:
        for key in (sku_id, "*"):
            price = self.table.get(key, {}).get(plan)
            if price is not None:
                return price
        return None

    def estimate(self, sku_id: str, plan_name: str, seats: int) -> Optional[Cost]:
        """None when no price is configured for this SKU and plan (so the cost stays blank
        instead of showing a made-up number)."""
        plan = normalise_plan(plan_name)
        if plan == "TRIAL":
            return Cost(0.0, 0.0, 0.0, 0.0)
        price = self.price_for(sku_id, plan)
        if price is None:
            return None
        if plan == "ANNUAL_YEARLY_PAY":
            yearly = price * seats
            return Cost(price, round(yearly / 12, 2), round(yearly, 2), round(yearly, 2))
        monthly = price * seats
        term = round(monthly * 12, 2) if plan in ANNUAL_PLANS else None
        return Cost(price, round(monthly, 2), round(monthly * 12, 2), term)
