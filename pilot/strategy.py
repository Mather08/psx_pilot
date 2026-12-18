"""Swing-trading rules (holding 2-10 days): engine signals + holdings -> intended orders.

Pure functions: no screen, network or database access, so every rule is unit-tested.
The engine decides *what* is worth owning; price action decides *when*. Sells are planned
before buys. The risk guard (risk.py) still vets every order afterwards.
The day-trading rules live in daytrade.py.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta

from .models import OrderIntent, Position, Signal
from .settings import Settings
from .technicals import swing_setup


@dataclass
class DayPlan:
    sells: list[OrderIntent] = field(default_factory=list)
    buys: list[OrderIntent] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)   # (symbol, why)

    @property
    def orders(self) -> list[OrderIntent]:
        return self.sells + self.buys


def trading_days_old(price_date: date, today: date) -> int:
    """Weekdays strictly between price_date and today (same rule as the engine's freshness.py)."""
    n, d = 0, price_date + timedelta(days=1)
    while d < today:
        n += d.weekday() < 5
        d += timedelta(days=1)
    return n


def trading_days_held(opened: date, today: date) -> int:
    """Weekdays after the buying day, up to and including today."""
    return trading_days_old(opened, today) + (today > opened and today.weekday() < 5)


def is_fresh(sig: Signal | None, today: date) -> bool:
    return bool(sig and sig.price and sig.price_date and trading_days_old(sig.price_date, today) == 0)


def to_tick(price: float, tick: float, up: bool = False) -> float:
    steps = price / tick
    steps = math.ceil(steps - 1e-9) if up else math.floor(steps + 1e-9)
    return round(steps * tick, 4)


def stop_pct(s: Settings, sig: Signal | None) -> float:
    """Stop-loss distance: the fixed % or a multiple of daily volatility, whichever is wider."""
    vol = sig.daily_vol_pct if sig and sig.daily_vol_pct else 0.0
    return max(s.stop_loss_pct, s.stop_vol_multiple * vol)


# --- sells -------------------------------------------------------------------------------

def sell_rule(pos: Position, sig: Signal | None, s: Settings, today: date) -> tuple[str, str] | None:
    """(rule, reason) if this holding should be sold today, else None. First match wins."""
    if not is_fresh(sig, today):
        return None
    price = sig.price
    pnl_pct = (price / pos.avg_cost - 1) * 100
    stop = stop_pct(s, sig)
    if pnl_pct <= -stop:
        return "stop_loss", f"{pnl_pct:+.1f}% from cost hit the {stop:.1f}% stop-loss"
    peak = max(pos.peak or pos.avg_cost, price)
    if s.trail_trigger_pct and (peak / pos.avg_cost - 1) * 100 >= s.trail_trigger_pct \
            and price <= peak * (1 - s.trail_pct / 100):
        return "trailing_stop", (f"fell {(1 - price / peak) * 100:.1f}% from its high of Rs {peak:,.2f} "
                                 f"(trailing stop {s.trail_pct:g}%); {pnl_pct:+.1f}% from cost")
    tp = s.take_profit_pct
    if tp is None:
        if sig.fair_value and price >= sig.fair_value:
            return "take_profit", f"price Rs {price:,.2f} reached fair value Rs {sig.fair_value:,.2f}"
    elif pnl_pct >= tp:
        return "take_profit", f"{pnl_pct:+.1f}% from cost reached the {tp:g}% target"
    if s.trend_exit and sig.tech and price < sig.tech.sma50:
        return "trend_broken", f"closed below its 50-day average (Rs {sig.tech.sma50:,.2f}); {pnl_pct:+.1f}% from cost"
    if s.sell_on_watch and sig.action == "Watch":
        return "rating_watch", "engine rating fell to Watch"
    held = trading_days_held(pos.opened, today)
    if s.max_hold_days and held >= s.max_hold_days:
        return "time_limit", f"held {held} trading days (limit {s.max_hold_days}); {pnl_pct:+.1f}% from cost"
    return None


def plan_sells(positions: dict[str, Position], signals: dict[str, Signal], s: Settings,
               today: date, plan: DayPlan) -> None:
    for sym, pos in sorted(positions.items()):
        if pos.strategy == "day":     # owned by the day-trading session, which sells it the same day
            continue
        sig = signals.get(sym)
        if not is_fresh(sig, today):
            plan.skipped.append((sym, "held, but no fresh price to judge a sale"))
            continue
        hit = sell_rule(pos, sig, s, today)
        if not hit:
            continue
        rule, reason = hit
        slip = s.stop_slippage_pct if rule in ("stop_loss", "trailing_stop", "trend_broken") else s.limit_slippage_pct
        limit = to_tick(sig.price * (1 - slip / 100), s.tick_size, up=True)
        plan.sells.append(OrderIntent("SELL", sym, pos.qty, limit, rule, reason))


# --- buys --------------------------------------------------------------------------------

def buy_reason(sig: Signal, s: Settings, today: date, positions: dict[str, Position],
               recent_sells: dict[str, date]) -> str | None:
    """None if the stock qualifies as a buy candidate, else why not."""
    hold_ok = s.swing_timing and s.swing_allow_hold and sig.action == "Hold"
    if sig.action != "Buy" and not hold_ok:
        return f"engine rating is {sig.action}"
    if sig.symbol in s.exclude_symbols:
        return "on the never-buy list"
    if not is_fresh(sig, today):
        return "price is stale"
    if sig.symbol in positions:
        return "already held"
    sold = recent_sells.get(sig.symbol)
    if sold and (today - sold).days < s.cooldown_days:
        return f"sold on {sold}, cooling down for {s.cooldown_days} days"
    if sig.traded_value is None or sig.traded_value < s.min_daily_traded_value:
        return "too little daily trading"
    if s.swing_timing:
        ok, label, _ = swing_setup(sig.tech)
        return None if ok else label
    if sig.entry_status == "in_zone":
        return None
    if (sig.entry_status == "near" and s.allow_near_entry and sig.distance_to_entry_pct is not None
            and sig.distance_to_entry_pct <= s.near_entry_pct):
        return None
    if sig.distance_to_entry_pct is not None:
        return f"price {sig.distance_to_entry_pct:.1f}% above the entry price"
    return "no entry price"


def conviction(sig: Signal, s: Settings | None = None) -> float:
    if s is not None and s.swing_timing:
        return swing_setup(sig.tech)[2] * 100 + sig.composite
    return sig.composite * max(sig.upside_pct or 0.0, 0.0)


def weekly_target_reached(s: Settings, week_pnl: float) -> bool:
    return bool(s.weekly_target and s.stop_at_weekly_target and week_pnl >= s.weekly_target)


def plan_buys(signals: dict[str, Signal], positions: dict[str, Position], s: Settings, today: date,
              plan: DayPlan, *, spent_today: float = 0.0, spent_week: float = 0.0, week_pnl: float = 0.0,
              cash: float | None = None, recent_sells: dict[str, date] | None = None,
              invested: float | None = None) -> None:
    recent_sells = recent_sells or {}
    if weekly_target_reached(s, week_pnl):
        plan.skipped.append(("ALL", f"weekly target Rs {s.weekly_target:,.0f} reached (Rs {week_pnl:,.0f} this week); "
                                    "no new buys until Monday"))
        return
    candidates = []
    for sym, sig in signals.items():
        why = buy_reason(sig, s, today, positions, recent_sells)
        if why is None:
            candidates.append(sig)
        elif sig.action == "Buy":   # only explain the Buy-rated near-misses; the rest is noise
            plan.skipped.append((sym, why))

    if invested is None:
        invested = sum(p.cost for p in positions.values())
    invested -= sum(positions[o.symbol].cost for o in plan.sells if o.symbol in positions)
    budget_left = s.daily_budget - spent_today
    if s.weekly_buy_limit:
        budget_left = min(budget_left, s.weekly_buy_limit - spent_week)
    capital_left = s.max_total_capital - invested
    cash_left = cash if cash is not None else math.inf

    for sig in sorted(candidates, key=lambda g: conviction(g, s), reverse=True):
        limit = sig.price * (1 + s.limit_slippage_pct / 100)
        if not s.swing_timing and sig.entry_status == "in_zone" and sig.entry_price:
            limit = min(limit, sig.entry_price)
        limit = to_tick(limit, s.tick_size)
        amount = min(s.per_stock_cap, s.max_order, budget_left, capital_left, cash_left)
        qty = int(amount // (limit * s.lot_size)) * s.lot_size if amount > 0 else 0
        if qty <= 0 or qty * limit < s.min_order:
            plan.skipped.append((sig.symbol, f"budget left (Rs {max(amount, 0):,.0f}) is below the minimum order "
                                             f"(Rs {s.min_order:,.0f}) or one lot"))
            continue
        if s.swing_timing:
            _, label, _ = swing_setup(sig.tech)
            rule = "buy_breakout" if label.startswith("breakout") else "buy_pullback"
            reason = f"{label}; engine {sig.action}, score {sig.composite:.0f}"
        else:
            where = "at or below" if sig.entry_status == "in_zone" else f"{sig.distance_to_entry_pct:.1f}% above"
            rule = "buy_in_zone" if sig.entry_status == "in_zone" else "buy_near_entry"
            reason = (f"Buy rating, score {sig.composite:.0f}, upside {sig.upside_pct or 0:+.0f}%, "
                      f"price {where} entry Rs {sig.entry_price:,.2f}")
        o = OrderIntent("BUY", sig.symbol, qty, limit, rule, reason)
        plan.buys.append(o)
        budget_left -= o.value
        capital_left -= o.value
        cash_left -= o.value * (1 + s.cost_pct_per_side / 100)


def plan_day(signals: list[Signal], positions: dict[str, Position], s: Settings, today: date, *,
             spent_today: float = 0.0, spent_week: float = 0.0, week_pnl: float = 0.0,
             cash: float | None = None, recent_sells: dict[str, date] | None = None,
             invested: float | None = None) -> DayPlan:
    by_sym = {sig.symbol: sig for sig in signals}
    plan = DayPlan()
    plan_sells(positions, by_sym, s, today, plan)
    plan_buys(by_sym, positions, s, today, plan, spent_today=spent_today, spent_week=spent_week,
              week_pnl=week_pnl, cash=cash, recent_sells=recent_sells, invested=invested)
    return plan
