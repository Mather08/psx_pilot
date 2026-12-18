"""How old is the stored price data, in PSX trading days?

PSX trades Monday–Friday. A price is 'stale' once a full trading day has finished after it.
Today's own session is not counted, because it may still be running. Public holidays are
not modelled, so the answer can be one day too cautious around a holiday.
"""
from __future__ import annotations

from datetime import date, timedelta


def trading_days_old(price_date: date, today: date) -> int:
    """Weekdays strictly after ``price_date`` and strictly before ``today``."""
    if price_date >= today:
        return 0
    n, d = 0, price_date + timedelta(days=1)
    while d < today:
        if d.weekday() < 5:
            n += 1
        d += timedelta(days=1)
    return n


def is_stale(price_date: date | None, today: date) -> bool:
    return price_date is None or trading_days_old(price_date, today) >= 1
