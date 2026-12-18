"""Price-action indicators from daily OHLCV history, and the swing entry setups built on them.

Pure functions on pandas data: no network, database or screen access.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

MIN_BARS = 55          # enough for a 50-day average plus a few days


@dataclass(frozen=True)
class Technicals:
    close: float
    sma20: float
    sma50: float
    rsi14: float
    high20: float              # highest close of the 20 days BEFORE this one
    vol_ratio: float           # today's volume / average of the previous 20 days
    daily_vol_pct: float       # 20-day standard deviation of daily returns, %
    avg_traded_value: float    # 20-day average of close x volume, PKR
    bars: int

    @property
    def uptrend(self) -> bool:
        return self.close > self.sma50 and self.sma20 > self.sma50


def indicators(hist: pd.DataFrame) -> pd.DataFrame:
    """One row per day with every indicator. ``hist`` has date, close, volume (sorted or not)."""
    h = hist.sort_values("date").reset_index(drop=True)
    c, v = h["close"].astype(float), h["volume"].astype(float).fillna(0)
    out = pd.DataFrame({"date": h["date"], "close": c, "volume": v})
    if "open" in h:
        out["open"] = h["open"].astype(float)
    out["sma20"] = c.rolling(20).mean()
    out["sma50"] = c.rolling(50).mean()
    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    out["rsi14"] = (100 - 100 / (1 + rs)).fillna(100.0)
    out["high20"] = c.shift(1).rolling(20).max()
    out["vol_ratio"] = v / v.shift(1).rolling(20).mean().replace(0, np.nan)
    out["daily_vol_pct"] = np.log(c).diff().rolling(20).std() * 100
    out["avg_traded_value"] = (c * v).rolling(20).mean()
    out["bars"] = np.arange(1, len(out) + 1)
    return out


def _f(x) -> float:
    return float(x) if x is not None and not (isinstance(x, float) and math.isnan(x)) else float("nan")


def from_row(row) -> Technicals | None:
    if row is None or row["bars"] < MIN_BARS or pd.isna(row["sma50"]):
        return None
    return Technicals(close=_f(row["close"]), sma20=_f(row["sma20"]), sma50=_f(row["sma50"]),
                      rsi14=_f(row["rsi14"]), high20=_f(row["high20"]),
                      vol_ratio=_f(row["vol_ratio"]) if pd.notna(row["vol_ratio"]) else 0.0,
                      daily_vol_pct=_f(row["daily_vol_pct"]), avg_traded_value=_f(row["avg_traded_value"]),
                      bars=int(row["bars"]))


def latest(hist: pd.DataFrame) -> Technicals | None:
    if hist is None or len(hist) < MIN_BARS:
        return None
    return from_row(indicators(hist).iloc[-1])


def swing_setup(t: Technicals | None) -> tuple[bool, str, float]:
    """(qualifies, label, score). Score ranks candidates; higher is stronger."""
    if t is None:
        return False, "not enough price history", 0.0
    if not t.uptrend:
        return False, "not in an uptrend (below the 50-day average)", 0.0
    if t.rsi14 > 75:
        return False, f"overbought (RSI {t.rsi14:.0f})", 0.0
    if t.close >= t.high20 and t.vol_ratio >= 1.5:
        return True, f"breakout to a 20-day high on {t.vol_ratio:.1f}x volume", 2 + min(t.vol_ratio, 4) / 4
    if abs(t.close / t.sma20 - 1) <= 0.03 and 40 <= t.rsi14 <= 60:
        return True, f"pullback to the 20-day average (RSI {t.rsi14:.0f})", 1.5 + (60 - t.rsi14) / 40
    return False, "uptrend, waiting for a pullback or breakout", 0.0
