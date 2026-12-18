"""Plain data passed between the engine bridge, strategy, risk guard, brokers and journal."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from .technicals import Technicals

Side = Literal["BUY", "SELL"]


@dataclass(frozen=True)
class Signal:
    """The engine's view of one stock today."""
    symbol: str
    sector: str
    action: str                    # Buy / Hold / Watch
    composite: float
    price: float | None
    price_date: date | None
    fair_value: float | None = None
    upside_pct: float | None = None
    entry_price: float | None = None
    entry_status: str = "na"       # in_zone / near / wait / na
    distance_to_entry_pct: float | None = None
    traded_value: float | None = None   # 20-day average daily traded value, PKR
    daily_vol_pct: float | None = None  # EWMA daily volatility, %
    name: str = ""
    tech: Technicals | None = None      # price-action indicators from daily history


@dataclass
class Position:
    symbol: str
    qty: int
    avg_cost: float
    opened: date
    peak: float | None = None    # highest price since buying (trailing stop)
    strategy: str = "swing"      # which strategy owns it: day positions are sold the same day

    @property
    def cost(self) -> float:
        return self.qty * self.avg_cost


@dataclass(frozen=True)
class Quote:
    """A live quote during the session (PSX Data Portal company page)."""
    symbol: str
    price: float
    open: float | None
    high: float | None
    low: float | None
    prev_close: float | None     # LDCP
    volume: float | None
    as_of: datetime | None = None
    bid: float | None = None     # best buy price (from the trading app)
    ask: float | None = None     # best sell price

    @property
    def change_pct(self) -> float | None:
        return (self.price / self.prev_close - 1) * 100 if self.prev_close else None


@dataclass(frozen=True)
class OrderIntent:
    side: Side
    symbol: str
    qty: int
    limit_price: float
    rule: str          # e.g. buy_in_zone, stop_loss, take_profit, rating_watch, time_limit
    reason: str        # one human-readable line

    @property
    def value(self) -> float:
        return self.qty * self.limit_price


@dataclass(frozen=True)
class Verdict:
    approved: bool
    order: OrderIntent | None   # possibly shrunk; None when blocked
    reason: str = ""


@dataclass(frozen=True)
class OrderResult:
    status: str                  # filled / placed / dryrun / rejected / error / cancelled
    broker_ref: str = ""
    fill_qty: int = 0
    fill_price: float = 0.0
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status in ("filled", "placed", "dryrun")
