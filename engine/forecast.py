"""Price ranges for 1 week … 1 year, with a backtest of how often such ranges held.

Method (deliberately simple and checkable):

1. Volatility: an EWMA (λ = 0.94) of daily log returns from PSX's official daily closes.
2. Range: an 80% band around today's price, ``price × exp(± z · c_h · σ · √h)`` for a horizon of
   ``h`` trading days. The median is today's price – over these horizons nobody can reliably
   call the direction, so the statistical model doesn't try.
3. Calibration ``c_h``: PSX has fatter tails than a normal distribution, so the band is widened
   (or narrowed) until 80% of *past* outcomes fell inside it. Forecasts are replayed from many
   past dates (every 5 trading days) for the companies being analysed.
4. Honest check: ``c_h`` is fitted on the earliest 70% of those past forecasts and tested on the
   latest 30% it never saw. That holdout coverage is what the app reports as the accuracy.

The fundamental view (moving toward fair value) is shown separately in the app; it can't be
backtested here because past fair values aren't stored.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

HORIZONS: dict[str, int] = {"1W": 5, "1M": 21, "3M": 63, "6M": 126, "1Y": 252}
Z80 = 1.2815515655446004          # two-sided 80% band of a normal distribution
LAMBDA = 0.94                     # EWMA decay (RiskMetrics daily)
MIN_OBS = 120                     # ~6 months of closes before a forecast is made
STEP = 5                          # replay a forecast every 5 trading days
MIN_SAMPLES = 60                  # fewer past forecasts than this → no calibration


def ewma_vol(logret: np.ndarray, lam: float = LAMBDA) -> np.ndarray:
    """σ after each return: element t uses returns 0..t only (no look-ahead)."""
    out = np.empty(len(logret))
    v = float(np.var(logret[:20])) if len(logret) >= 2 else 0.0
    for i, r in enumerate(logret):
        v = lam * v + (1 - lam) * r * r
        out[i] = np.sqrt(v)
    return out


@dataclass
class Replay:
    """Standardised outcomes of past forecasts: realised log move ÷ (σ·√h)."""
    z: np.ndarray
    origin: np.ndarray       # origin dates (datetime64), to split chronologically


def replay(closes: pd.Series, h: int) -> Replay:
    c = closes.dropna()
    c = c[c > 0]
    if len(c) < MIN_OBS + h + 1:
        return Replay(np.array([]), np.array([], dtype="datetime64[ns]"))
    logc = np.log(c.to_numpy(float))
    sig = ewma_vol(np.diff(logc))
    idx = np.arange(MIN_OBS, len(c) - h, STEP)
    s = sig[idx - 1] * np.sqrt(h)
    ok = s > 0
    z = (logc[idx + h] - logc[idx])[ok] / s[ok]
    return Replay(z, c.index.to_numpy()[idx][ok])


def calibrate(replays: list[Replay]) -> dict:
    """Pool past forecasts across companies; fit on the earliest 70%, test on the rest."""
    z = np.concatenate([r.z for r in replays]) if replays else np.array([])
    if len(z) < MIN_SAMPLES:
        return {"samples": int(len(z)), "factor": 1.0, "raw_coverage": None, "holdout_coverage": None,
                "enough": False}
    origin = np.concatenate([r.origin for r in replays])
    order = np.argsort(origin, kind="stable")
    z = z[order]
    cut = int(len(z) * 0.7)
    fit = np.quantile(np.abs(z[:cut]), 0.8) / Z80
    holdout = float(np.mean(np.abs(z[cut:]) <= Z80 * fit))
    return {
        "samples": int(len(z)),
        "factor": float(np.quantile(np.abs(z), 0.8) / Z80),   # live forecasts use all the history
        "raw_coverage": float(np.mean(np.abs(z) <= Z80)),      # uncalibrated normal band
        "holdout_coverage": holdout,                           # calibrated band on unseen periods
        "enough": True,
    }


def forecast(history: pd.DataFrame, latest: dict[str, tuple[pd.Timestamp, float]] | None = None) -> dict:
    """Ranges for every symbol in ``history`` (columns symbol, date, close).

    ``latest`` optionally supplies a newer quote per symbol (date, price) than the history has.
    """
    latest = latest or {}
    series: dict[str, pd.Series] = {}
    for sym, g in history.sort_values("date").groupby("symbol"):
        s = g.set_index("date")["close"].astype(float)
        if sym in latest and latest[sym][1] and latest[sym][0] > s.index.max():
            s.loc[latest[sym][0]] = latest[sym][1]
        series[sym] = s

    calib = {k: calibrate([replay(s, h) for s in series.values()]) for k, h in HORIZONS.items()}

    items, notes = [], []
    for sym, s in series.items():
        c = s.dropna()
        c = c[c > 0]
        if len(c) < MIN_OBS:
            notes.append(f"{sym}: only {len(c)} daily closes – needs about 6 months for a range.")
            continue
        sig = ewma_vol(np.diff(np.log(c.to_numpy(float))))[-1]
        price = float(c.iloc[-1])
        ranges = {}
        for k, h in HORIZONS.items():
            half = Z80 * calib[k]["factor"] * sig * np.sqrt(h)
            ranges[k] = {"low": price * float(np.exp(-half)), "median": price, "high": price * float(np.exp(half))}
        tail = c.iloc[-260:]
        items.append({
            "symbol": sym, "price": price, "date": c.index[-1].date().isoformat(), "observations": int(len(c)),
            "vol_annual": float(sig * np.sqrt(252) * 100), "ranges": ranges,
            "series": [[d.date().isoformat(), float(v)] for d, v in tail.items()],
        })
    return {"horizons": HORIZONS, "calibration": calib, "items": items, "notes": notes, "band": 0.8}
