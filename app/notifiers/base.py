"""Notifier interface + shared message formatting (spec §8 + amendments A2)."""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import Alert

DASHBOARD_URL = "http://localhost:8000"


def format_alert_message(alert: Alert, bag_legs: int = 2) -> str:
    dep, ret = alert.departure_date, alert.return_date
    lines = [
        f"[FARE DROP] SIN -> {alert.route} "
        f"({alert.carrier_name or alert.carrier_code} {alert.cabin.title()})",
        _price_line(alert),
        f"Dates: {dep:%b %d} - {ret:%b %d}, {ret.year} "
        f"({(ret - dep).days} days)",
        f"Reason: {alert.reason}",
    ]
    if alert.competitor_summary:
        lines.append(f"vs. Rivals: {alert.competitor_summary}")
    if alert.bag_addon_sgd > 0:
        lines.append(f"Bag: +S${alert.bag_addon_sgd} for 20kg "
                     f"({bag_legs} legs)")
    else:
        lines.append("Bag: 20kg included")
    lines.append(f"Dashboard: {DASHBOARD_URL}")
    return "\n".join(lines)


def _price_line(alert: Alert) -> str:
    base = f"Price: S${alert.new_price_sgd} round-trip"
    if alert.prev_price_sgd is not None and alert.delta_sgd is not None:
        if alert.delta_sgd <= 0:
            return f"{base} (down S${-alert.delta_sgd} " \
                   f"from S${alert.prev_price_sgd})"
        return base
    return f"{base} (new floor)"


class Notifier(ABC):
    name: str = "base"

    @abstractmethod
    async def send(self, alert: Alert) -> bool:
        """Deliver one alert. Return True on success; never raise."""
