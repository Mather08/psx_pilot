"""Load and validate the bot's settings from `.env`.

Every value has a default that keeps the bot safe (signals mode, live trading off). A missing
or out-of-range value raises SettingsError before the bot does anything.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from datetime import time
from pathlib import Path

from . import ROOT

MODES = ("signals", "paper", "dryrun", "live")
STRATEGIES = ("swing", "day")
OBJECTIVES = ("Balanced", "Value", "Income", "Growth")


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    mode: str = "signals"
    strategy: str = "swing"            # swing (2-10 days) or day (same-day, session loop)
    live_trading_enabled: bool = False
    confirm_each_order: bool = True

    # Weekly money management (both strategies)
    weekly_buy_limit: float = 0        # total new buying per Mon-Fri week; 0 = off
    weekly_target: float = 0           # weekly P&L target; 0 = off. Never raises risk.
    stop_at_weekly_target: bool = True # no new buys for the rest of the week once reached

    # Money limits (PKR)
    daily_budget: float = 50_000
    max_total_capital: float = 500_000
    max_per_stock_pct: float = 20
    max_order: float = 25_000
    min_order: float = 5_000           # smaller buys are skipped: costs would eat them
    max_orders_per_day: int = 10
    daily_loss_limit: float = 5_000
    max_drawdown_pct: float = 10

    # Universe
    sectors: tuple[str, ...] = ("CEMENT", "FERTILIZER")
    include_symbols: tuple[str, ...] = ()
    exclude_symbols: tuple[str, ...] = ()
    min_daily_traded_value: float = 1_000_000

    # Swing strategy
    swing_timing: bool = True          # price-action entry (trend + pullback/breakout) instead of the engine's entry zone
    swing_allow_hold: bool = True      # Hold-rated stocks may be bought on a strong setup (Buy always may)
    allow_near_entry: bool = True      # (timing off) buy slightly above the engine's entry price
    near_entry_pct: float = 3
    stop_loss_pct: float = 4
    stop_vol_multiple: float = 2       # stop = max(stop_loss_pct, multiple x daily volatility)
    take_profit: str = "6"             # a percentage such as "6", or "fair_value"
    trail_trigger_pct: float = 3       # trailing stop starts once this far in profit (0 = off)
    trail_pct: float = 3               # ...and sells this far below the highest close since buying
    trend_exit: bool = True            # sell when the close falls below the 50-day average
    sell_on_watch: bool = True
    max_hold_days: int = 10            # trading days; 0 = no time limit
    cooldown_days: int = 5

    # Day-trading strategy (all positions are sold the same day)
    day_min_traded_value: float = 20_000_000
    day_min_vol_pct: float = 1.2       # average daily move needed to be worth day trading
    day_watchlist_size: int = 12
    day_max_below_sma_pct: float = 5   # skip stocks more than this far under their 20-day average
    day_setups: tuple[str, ...] = ("model",)   # model = gap-reversal model (daymodel.py); breakout, bounce
    day_breakeven_after_pct: float = 2.0      # once up this much, never let the trade turn into a loss
    day_model_entry_start: time = time(9, 35) # the model buys near the open...
    day_model_last_entry: time = time(12, 0)  # ...and not later than this (price must still be near the open)
    day_model_min_edge: float = 0.4           # expected % by the close, before costs, to buy at all
    day_model_max_chase_pct: float = 0.3      # never pay more than this above today's open
    day_breakout_near_pct: float = 0.2 # within this of the day's high counts as a breakout
    day_dip_pct: float = 1.0           # bounce: the low must be this far under the open
    day_bounce_pct: float = 0.5        # bounce: and the price this far back up off the low
    day_max_drop_pct: float = 4        # bounce: not when the stock is down more than this
    day_learn_window: int = 20         # learning looks at each setup's last N trades
    day_learn_min_trades: int = 6      # ...and pauses a setup only after this many
    day_poll_minutes: float = 5        # new buys are considered at this interval
    day_refresh_seconds: float = 20    # prices, the screen and exit checks refresh this often in between
    day_entry_start: time = time(10, 15)
    day_last_entry: time = time(14, 0)
    day_exit_time: time = time(15, 15)
    day_take_profit_pct: float = 0.0         # 0 = no fixed target: hold winners to the exit time (the data says targets cut the edge)
    day_stop_loss_pct: float = 2.0
    day_trail_trigger_pct: float = 3.0
    day_trail_pct: float = 1.5
    day_min_change_pct: float = 0.3
    day_max_change_pct: float = 4
    day_max_positions: int = 3
    limit_slippage_pct: float = 0.5
    stop_slippage_pct: float = 1.5
    max_price_deviation_pct: float = 3
    lot_size: int = 1                  # to confirm with the broker
    tick_size: float = 0.01            # to confirm with the broker
    cost_pct_per_side: float = 0.25    # estimated brokerage + fees + taxes, to confirm

    # Engine
    engine_objective: str = "Balanced"
    margin_of_safety: float = 0.10

    # Trading window (Pakistan time; check current PSX session hours, Friday differs)
    trading_start: time = time(9, 32)
    trading_end: time = time(15, 0)

    # Desktop trading app
    trading_app_path: str = ""
    trading_app_window: str = ""
    trading_app_username: str = ""

    data_dir: Path = field(default=ROOT / "data")

    @property
    def take_profit_pct(self) -> float | None:
        """None means 'sell at the engine's fair value'."""
        return None if self.take_profit == "fair_value" else float(self.take_profit)

    @property
    def per_stock_cap(self) -> float:
        return self.max_total_capital * self.max_per_stock_pct / 100

    def with_mode(self, mode: str) -> "Settings":
        s = replace(self, mode=mode)
        s.validate()
        return s

    def validate(self) -> None:
        problems = []
        if self.mode not in MODES:
            problems.append(f"MODE must be one of {', '.join(MODES)}")
        if self.strategy not in STRATEGIES:
            problems.append(f"STRATEGY must be one of {', '.join(STRATEGIES)}")
        if self.min_order < 0 or self.min_order > self.max_order:
            problems.append("MIN_ORDER_PKR must be between 0 and MAX_ORDER_PKR")
        if self.weekly_buy_limit < 0 or self.weekly_target < 0:
            problems.append("WEEKLY_BUY_LIMIT_PKR and WEEKLY_TARGET_PKR cannot be negative (0 = off)")
        for name in ("day_stop_loss_pct", "day_poll_minutes", "trail_pct", "day_trail_pct"):
            if getattr(self, name) <= 0:
                problems.append(f"{name.upper()} must be greater than 0")
        if self.day_take_profit_pct < 0:
            problems.append("DAY_TAKE_PROFIT_PCT can't be negative (0 = no fixed target)")
        if not self.day_model_entry_start < self.day_model_last_entry < self.day_exit_time:
            problems.append("The model's buy window must end before the day exit time")
        if not self.day_entry_start < self.day_last_entry < self.day_exit_time:
            problems.append("Day trading times must run DAY_ENTRY_START < DAY_LAST_ENTRY < DAY_EXIT_TIME")
        if not 5 <= self.day_refresh_seconds <= 600:
            problems.append("DAY_REFRESH_SECONDS must be between 5 and 600")
        bad = [x for x in self.day_setups if x not in ("model", "breakout", "bounce")]
        if bad:
            raise ValueError(f"DAY_SETUPS: unknown setup {bad[0]!r} (use model, breakout, bounce)")
        if self.day_max_positions < 1 or self.day_watchlist_size < 1:
            problems.append("DAY_MAX_POSITIONS and DAY_WATCHLIST_SIZE must be at least 1")
        if self.engine_objective not in OBJECTIVES:
            problems.append(f"ENGINE_OBJECTIVE must be one of {', '.join(OBJECTIVES)}")
        for name in ("daily_budget", "max_total_capital", "max_order", "daily_loss_limit",
                     "stop_loss_pct", "limit_slippage_pct", "stop_slippage_pct",
                     "max_price_deviation_pct", "tick_size", "max_drawdown_pct"):
            if getattr(self, name) <= 0:
                problems.append(f"{name.upper()} must be greater than 0")
        if not 0 < self.max_per_stock_pct <= 100:
            problems.append("MAX_PER_STOCK_PCT must be between 0 and 100")
        if self.daily_budget > self.max_total_capital:
            problems.append("DAILY_BUDGET_PKR cannot exceed MAX_TOTAL_CAPITAL_PKR")
        if self.max_orders_per_day < 1 or self.lot_size < 1:
            problems.append("MAX_ORDERS_PER_DAY and LOT_SIZE must be at least 1")
        if self.max_hold_days < 0 or self.cooldown_days < 0:
            problems.append("MAX_HOLD_DAYS and COOLDOWN_DAYS cannot be negative")
        if not 0 <= self.margin_of_safety < 1:
            problems.append("MARGIN_OF_SAFETY must be a fraction, e.g. 0.10")
        if self.take_profit != "fair_value":
            try:
                if float(self.take_profit) <= 0:
                    raise ValueError
            except ValueError:
                problems.append("TAKE_PROFIT must be 'fair_value' or a positive percentage")
        if self.trading_start >= self.trading_end:
            problems.append("TRADING_START must be before TRADING_END")
        if not self.sectors and not self.include_symbols:
            problems.append("Set SECTORS or INCLUDE_SYMBOLS")
        if problems:
            raise SettingsError("Invalid settings:\n- " + "\n- ".join(problems))


# --- .env parsing --------------------------------------------------------------------------

def _bool(v: str) -> bool:
    if v.strip().lower() in ("1", "true", "yes", "on"):
        return True
    if v.strip().lower() in ("0", "false", "no", "off", ""):
        return False
    raise SettingsError(f"Not a true/false value: {v!r}")


def _list(v: str) -> tuple[str, ...]:
    return tuple(s.strip().upper() for s in v.split(",") if s.strip())


def _time(v: str) -> time:
    h, m = v.strip().split(":")
    return time(int(h), int(m))


# env name -> (field, parser)
_ENV = {
    "MODE": ("mode", str.strip),
    "STRATEGY": ("strategy", lambda v: v.strip().lower()),
    "WEEKLY_BUY_LIMIT_PKR": ("weekly_buy_limit", float),
    "WEEKLY_TARGET_PKR": ("weekly_target", float),
    "STOP_AT_WEEKLY_TARGET": ("stop_at_weekly_target", _bool),
    "SWING_TIMING": ("swing_timing", _bool),
    "SWING_ALLOW_HOLD": ("swing_allow_hold", _bool),
    "TRAIL_TRIGGER_PCT": ("trail_trigger_pct", float),
    "TRAIL_PCT": ("trail_pct", float),
    "TREND_EXIT": ("trend_exit", _bool),
    "DAY_MIN_TRADED_VALUE_PKR": ("day_min_traded_value", float),
    "DAY_MIN_VOL_PCT": ("day_min_vol_pct", float),
    "DAY_WATCHLIST_SIZE": ("day_watchlist_size", int),
    "DAY_POLL_MINUTES": ("day_poll_minutes", float),
    "DAY_REFRESH_SECONDS": ("day_refresh_seconds", float),
    "DAY_ENTRY_START": ("day_entry_start", _time),
    "DAY_LAST_ENTRY": ("day_last_entry", _time),
    "DAY_EXIT_TIME": ("day_exit_time", _time),
    "DAY_TAKE_PROFIT_PCT": ("day_take_profit_pct", float),
    "DAY_STOP_LOSS_PCT": ("day_stop_loss_pct", float),
    "DAY_TRAIL_TRIGGER_PCT": ("day_trail_trigger_pct", float),
    "DAY_TRAIL_PCT": ("day_trail_pct", float),
    "DAY_MIN_CHANGE_PCT": ("day_min_change_pct", float),
    "DAY_MAX_CHANGE_PCT": ("day_max_change_pct", float),
    "DAY_MAX_POSITIONS": ("day_max_positions", int),
    "DAY_MAX_BELOW_SMA_PCT": ("day_max_below_sma_pct", float),
    "DAY_SETUPS": ("day_setups", lambda v: tuple(x.lower() for x in _list(v))),
    "DAY_BREAKOUT_NEAR_PCT": ("day_breakout_near_pct", float),
    "DAY_DIP_PCT": ("day_dip_pct", float),
    "DAY_BOUNCE_PCT": ("day_bounce_pct", float),
    "DAY_MAX_DROP_PCT": ("day_max_drop_pct", float),
    "DAY_LEARN_WINDOW": ("day_learn_window", int),
    "DAY_LEARN_MIN_TRADES": ("day_learn_min_trades", int),
    "DAY_BREAKEVEN_AFTER_PCT": ("day_breakeven_after_pct", float),
    "DAY_MODEL_ENTRY_START": ("day_model_entry_start", _time),
    "DAY_MODEL_LAST_ENTRY": ("day_model_last_entry", _time),
    "DAY_MODEL_MIN_EDGE": ("day_model_min_edge", float),
    "DAY_MODEL_MAX_CHASE_PCT": ("day_model_max_chase_pct", float),
    "LIVE_TRADING_ENABLED": ("live_trading_enabled", _bool),
    "CONFIRM_EACH_ORDER": ("confirm_each_order", _bool),
    "DAILY_BUDGET_PKR": ("daily_budget", float),
    "MAX_TOTAL_CAPITAL_PKR": ("max_total_capital", float),
    "MAX_PER_STOCK_PCT": ("max_per_stock_pct", float),
    "MAX_ORDER_PKR": ("max_order", float),
    "MIN_ORDER_PKR": ("min_order", float),
    "MAX_ORDERS_PER_DAY": ("max_orders_per_day", int),
    "DAILY_LOSS_LIMIT_PKR": ("daily_loss_limit", float),
    "MAX_DRAWDOWN_PCT": ("max_drawdown_pct", float),
    "SECTORS": ("sectors", _list),
    "INCLUDE_SYMBOLS": ("include_symbols", _list),
    "EXCLUDE_SYMBOLS": ("exclude_symbols", _list),
    "MIN_DAILY_TRADED_VALUE_PKR": ("min_daily_traded_value", float),
    "ALLOW_NEAR_ENTRY": ("allow_near_entry", _bool),
    "NEAR_ENTRY_PCT": ("near_entry_pct", float),
    "STOP_LOSS_PCT": ("stop_loss_pct", float),
    "STOP_VOL_MULTIPLE": ("stop_vol_multiple", float),
    "TAKE_PROFIT": ("take_profit", lambda v: v.strip().lower()),
    "SELL_ON_WATCH": ("sell_on_watch", _bool),
    "MAX_HOLD_DAYS": ("max_hold_days", int),
    "COOLDOWN_DAYS": ("cooldown_days", int),
    "LIMIT_SLIPPAGE_PCT": ("limit_slippage_pct", float),
    "STOP_SLIPPAGE_PCT": ("stop_slippage_pct", float),
    "MAX_PRICE_DEVIATION_PCT": ("max_price_deviation_pct", float),
    "LOT_SIZE": ("lot_size", int),
    "TICK_SIZE": ("tick_size", float),
    "COST_PCT_PER_SIDE": ("cost_pct_per_side", float),
    "ENGINE_OBJECTIVE": ("engine_objective", lambda v: v.strip().capitalize()),
    "MARGIN_OF_SAFETY": ("margin_of_safety", float),
    "TRADING_START": ("trading_start", _time),
    "TRADING_END": ("trading_end", _time),
    "TRADING_APP_PATH": ("trading_app_path", str.strip),
    "TRADING_APP_WINDOW": ("trading_app_window", str.strip),
    "TRADING_APP_USERNAME": ("trading_app_username", str.strip),
    "PSX_DATA_DIR": ("data_dir", lambda v: (ROOT / v).resolve()),
}


def load(env_file: Path | None = None, environ: dict[str, str] | None = None) -> Settings:
    """Settings from `.env` (or ``environ`` in tests). Unknown keys are ignored."""
    if environ is None:
        from dotenv import dotenv_values
        path = env_file or ROOT / ".env"
        environ = {**{k: v for k, v in dotenv_values(path).items() if v is not None}}
    values = {}
    for key, (name, parse) in _ENV.items():
        if key in environ and str(environ[key]).strip() != "":
            try:
                values[name] = parse(str(environ[key]))
            except (ValueError, SettingsError) as exc:
                raise SettingsError(f"{key}: {exc}") from None
    s = Settings(**values)
    s.validate()
    return s
