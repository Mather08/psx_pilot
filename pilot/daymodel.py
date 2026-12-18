"""Day-trading model: which stock to buy at the open, learned from PSX daily prices.

What the data showed (92 liquid stocks, Oct 2025 - Dec 2026, tested walk-forward on days the model
had not seen):

* Liquid PSX stocks drift DOWN from the open to the close on average (about -0.3%); buying blindly at
  the open loses, and chasing stocks that open higher ("gap up") loses most.
* Stocks that open BELOW yesterday's close while the market as a whole opens UP recover into the close
  (mean reversion). Yesterday's close near its high, after a down day, adds to it.
* Picking the best-scored stock each day and holding it to the close made about +0.9% per trade after
  0.5% round-trip costs, positive in every month tested. Tight targets (1.5%) and tight stops (1%)
  threw that edge away; a ~2% stop with no fixed target kept almost all of it.

The model is a plain least-squares fit of the open->close return on eight standardised features
known at the open. It is refitted on the latest history at the start of every session, and it scores
its own recent out-of-sample record so the session log shows whether it is still working.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date

import numpy as np

log = logging.getLogger(__name__)

FEATURES = ("gap", "r1", "cloc", "trend", "volr", "mkt_r1", "mkt_gap", "rng")
COST_DEFAULT = 0.5     # % round trip


@dataclass
class Prior:
    """What is known about one stock before today's open (from its daily history)."""
    symbol: str
    prev_close: float
    r1: float          # yesterday's % change
    cloc: float        # where yesterday closed in its range, 0 = low, 1 = high
    trend: float       # % above/below its 20-day average
    volr: float        # yesterday's volume vs its 20-day average
    rng: float         # average daily range, % of the open
    liq: float         # average daily traded value, Rs


@dataclass
class DayModel:
    weights: np.ndarray
    mean: np.ndarray
    std: np.ndarray
    lo: np.ndarray
    hi: np.ndarray
    priors: dict[str, Prior]
    mkt_r1: float
    trained_on: int
    last_day: date | None
    recent: dict = field(default_factory=dict)      # out-of-sample record of the recent past

    def predict(self, symbol: str, open_: float, mkt_gap: float) -> float | None:
        """Expected open->close % (before costs) for buying `symbol` at today's open."""
        p = self.priors.get(symbol)
        if p is None or not open_ or not p.prev_close:
            return None
        x = np.array([(open_ / p.prev_close - 1) * 100, p.r1, p.cloc, p.trend, p.volr,
                      self.mkt_r1, mkt_gap, p.rng])
        x = (np.clip(x, self.lo, self.hi) - self.mean) / self.std
        return float(self.weights[0] + x @ self.weights[1:])


def _frame(hist, min_liq: float):
    """Feature table, one row per stock-day, from daily OHLCV (columns symbol,date,open,high,low,close,volume)."""
    import pandas as pd
    df = hist[(hist.open > 0) & (hist.high >= hist.low) & (hist.close > 0)].sort_values(["symbol", "date"]).copy()
    df["tv"] = df.close * df.volume
    g = df.groupby("symbol", group_keys=False)
    df["pc"], df["pc2"] = g.close.shift(1), g.close.shift(2)
    df["ph"], df["pl"], df["pv"] = g.high.shift(1), g.low.shift(1), g.volume.shift(1)
    df["liq"] = g.tv.transform(lambda x: x.rolling(20, min_periods=10).mean().shift(1))
    df["sma20"] = g.close.transform(lambda x: x.rolling(20, min_periods=15).mean().shift(1))
    df["vavg"] = g.volume.transform(lambda x: x.rolling(20, min_periods=10).mean().shift(2))
    df["rng"] = g.apply(lambda x: ((x.high - x.low) / x.open).rolling(20, min_periods=10).mean().shift(1)) * 100
    d = df.dropna(subset=["pc", "pc2", "sma20", "vavg", "liq", "rng"]).copy()
    d = d[d.liq >= min_liq]
    d["gap"] = (d.open / d.pc - 1) * 100
    d["r1"] = (d.pc / d.pc2 - 1) * 100
    d["cloc"] = ((d.pc - d.pl) / (d.ph - d.pl).replace(0, np.nan)).fillna(0.5)
    d["trend"] = (d.pc / d.sma20 - 1) * 100
    d["volr"] = d.pv / d.vavg
    day = d.groupby("date")
    d["mkt_r1"], d["mkt_gap"] = day.r1.transform("mean"), day.gap.transform("mean")
    d["oc"] = (d.close / d.open - 1) * 100
    d = d[(d.gap.abs() < 10) & d.oc.notna()]
    return df, d


def _fit(X: np.ndarray, y: np.ndarray):
    lo, hi = np.percentile(X, 1, axis=0), np.percentile(X, 99, axis=0)
    Xc = np.clip(X, lo, hi)
    mean, std = Xc.mean(axis=0), Xc.std(axis=0)
    std[std == 0] = 1
    A = np.c_[np.ones(len(Xc)), (Xc - mean) / std]
    w, *_ = np.linalg.lstsq(A, y, rcond=None)
    return w, mean, std, lo, hi


def _score(w, mean, std, lo, hi, X):
    return w[0] + ((np.clip(X, lo, hi) - mean) / std) @ w[1:]


def train(hist, min_liq: float = 20e6, cost: float = COST_DEFAULT, min_edge: float = 0.4,
          test_days: int = 60) -> DayModel | None:
    """Fit on all history; also replay the last `test_days` days walk-forward (refit every 20 days on
    earlier data only) to report how the model's picks actually did out of sample."""
    if hist is None or len(hist) == 0:
        return None
    df, d = _frame(hist, min_liq)
    if d.date.nunique() < 60:
        log.warning("Day model: only %d days of history; need 60", d.date.nunique())
        return None
    X, y = d[list(FEATURES)].to_numpy(float), d.oc.to_numpy(float)
    w, mean, std, lo, hi = _fit(X, y)

    # out-of-sample record of the recent past
    dates = sorted(d.date.unique())
    recent_picks = []
    start = max(len(dates) - test_days, 40)
    for i in range(start, len(dates), 20):
        tr = (d.date < dates[i]).to_numpy()
        te = ((d.date >= dates[i]) & (d.date < (dates[i + 20] if i + 20 < len(dates) else date.max))).to_numpy()
        if tr.sum() < 300 or te.sum() == 0:
            continue
        wi = _fit(X[tr], y[tr])
        p = _score(*wi, X[te])
        part = d[te].assign(p=p)
        best = part.sort_values("p").groupby("date").tail(1)
        recent_picks += [(r.date, r.symbol, r.p, r.oc - cost) for r in best.itertuples() if r.p >= min_edge]
    nets = [x[3] for x in recent_picks]
    recent = {"days": len(dates[start:]), "trades": len(nets),
              "avg_net": round(float(np.mean(nets)), 2) if nets else None,
              "win_rate": round(float(np.mean([n > 0 for n in nets])), 2) if nets else None,
              "picks": [(str(a), b, round(float(c), 2), round(float(e), 2)) for a, b, c, e in recent_picks[-10:]]}

    # what is known about each stock before the next open
    last = df.groupby("symbol").tail(1).set_index("symbol")
    g = df.groupby("symbol")
    priors = {}
    for sym, r in last.iterrows():
        h = g.get_group(sym)
        if len(h) < 22:
            continue
        pc, pc2 = float(h.close.iloc[-1]), float(h.close.iloc[-2])
        sma20 = float(h.close.tail(20).mean())
        vavg = float(h.volume.iloc[-21:-1].mean()) or 1.0
        rng = float(((h.high - h.low) / h.open).tail(20).mean() * 100)
        liq = float((h.close * h.volume).tail(20).mean())
        span = float(h.high.iloc[-1] - h.low.iloc[-1])
        priors[sym] = Prior(sym, pc, (pc / pc2 - 1) * 100,
                            (pc - float(h.low.iloc[-1])) / span if span > 0 else 0.5,
                            (pc / sma20 - 1) * 100, float(h.volume.iloc[-1]) / vavg, rng, liq)
    liquid = [p for p in priors.values() if p.liq >= min_liq]
    mkt_r1 = float(np.mean([p.r1 for p in liquid])) if liquid else 0.0
    return DayModel(w, mean, std, lo, hi, {p.symbol: p for p in liquid}, mkt_r1, len(d),
                    max(df.date) if len(df) else None, recent)


def describe(m: DayModel) -> str:
    r = m.recent
    weights = ", ".join(f"{f} {w:+.2f}" for f, w in zip(FEATURES, m.weights[1:]))
    rec = (f"last {r['days']} days out of sample: {r['trades']} picks, avg {r['avg_net']:+.2f}% after costs, "
           f"{r['win_rate'] * 100:.0f}% won" if r.get("trades") else "no out-of-sample picks yet")
    return f"Day model fitted on {m.trained_on} stock-days to {m.last_day}; {rec}. Weights: {weights}"
