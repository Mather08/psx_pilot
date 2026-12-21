"""Daily PSX picks: fetch today's PSX data, score it with the PSX Trader engine, write data/latest.json.

Run after PSX closes (about 16:30 Pakistan time, weekdays):

    .venv\\Scripts\\python run_daily.py               # fetch + analyse + write JSON
    .venv\\Scripts\\python run_daily.py --no-fetch    # analyse what is already stored (fast, offline)

Two kinds of suggestion per stock, both for the NEXT trading day:

* swing - the bot's swing rule (engine rating Buy/Hold + an uptrend pullback or breakout), with a
  limit price, a target and a volatility-based stop-loss. Hold 2-10 days.
* day   - the gap-reversal day model (daymodel.py) turned into a rule you can place by hand:
  "buy at the open only if it opens at or below Rs P, sell before the close". P is the highest
  open at which the model still expects DAY_MODEL_MIN_EDGE % before costs, assuming the market as a
  whole opens flat (gap 0).

Rules-based suggestions only, not investment advice. Nothing here places orders.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
import time as _time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from pilot import ROOT, daymodel, supa
from pilot import engine_bridge as eb
from pilot import settings as settings_mod
from pilot.strategy import buy_reason, stop_pct, to_tick
from pilot.technicals import swing_setup

log = logging.getLogger("psx_pilot")
PKT = timezone(timedelta(hours=5))
CIRCUIT_PCT = 7.5            # PSX daily price limit, used to bound the day-rule search
SCHEMA = 1


def load_settings(path: Path) -> settings_mod.Settings:
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return settings_mod.load(environ=env)


def next_trading_day(d: date) -> date:
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def r2(x: float | None) -> float | None:
    return None if x is None or not math.isfinite(x) else round(float(x), 2)


# --- swing --------------------------------------------------------------------------------

def swing_plan(sig, s, for_day: date) -> dict | None:
    """Same qualification as PSX Trader's swing buys; levels for a limit order placed by hand."""
    if buy_reason(sig, s, for_day, positions={}, recent_sells={}) is not None:
        return None
    ok, label, strength = swing_setup(sig.tech)
    close = sig.price
    limit = to_tick(close * (1 + s.limit_slippage_pct / 100), s.tick_size)
    vol = sig.daily_vol_pct or 0.0
    low = to_tick(close * (1 - max(vol, 1.0) / 200), s.tick_size)      # half a normal day's move under the close
    stop_dist = stop_pct(s, sig)
    stop = to_tick(limit * (1 - stop_dist / 100), s.tick_size, up=True)
    tp = s.take_profit_pct
    if tp is None:                                                    # fair_value
        if not sig.fair_value or sig.fair_value <= limit * 1.01:
            return None
        target = to_tick(sig.fair_value, s.tick_size)
    else:
        target = to_tick(limit * (1 + tp / 100), s.tick_size, up=True)
    move = (target / limit - 1) * 100
    return {
        "entry_low": low, "entry_limit": limit, "target": target, "stop_loss": stop,
        "expected_move_pct": r2(move), "net_after_costs_pct": r2(move - 2 * s.cost_pct_per_side),
        "risk_pct": r2(stop_dist), "setup_strength": r2(strength),
        "hold": "2-10 trading days; sell at the target or the stop, or if the rating drops to Watch",
        "reason": f"{label}; engine {sig.action}, score {sig.composite:.0f}",
    }


# --- day rule -----------------------------------------------------------------------------

def day_rule(model, sym: str, s, mkt_gap: float = 0.0) -> dict | None:
    """Highest open price at which the model still expects >= min edge (market gap assumed 0)."""
    p = model.priors.get(sym)
    if p is None:
        return None
    pc, edge = p.prev_close, s.day_model_min_edge
    e_flat = model.predict(sym, pc, mkt_gap)
    lo, hi = pc * (1 - CIRCUIT_PCT / 100), pc * (1 + CIRCUIT_PCT / 100)
    e_lo, e_hi = model.predict(sym, lo, mkt_gap), model.predict(sym, hi, mkt_gap)
    if e_lo is None or e_flat is None:
        return None
    if e_lo < edge and e_hi < edge:
        return None                      # never expected to beat the edge at any open
    if e_hi >= edge and e_lo >= edge:
        threshold, side = hi, "at or below"
    elif e_lo >= edge:                   # usual case: a lower open (gap down) helps
        a, b = lo, hi
        for _ in range(60):
            m = (a + b) / 2
            a, b = (m, b) if model.predict(sym, m, mkt_gap) >= edge else (a, m)
        threshold, side = a, "at or below"
    else:                                # model favours gap-ups for this stock (unusual)
        a, b = lo, hi
        for _ in range(60):
            m = (a + b) / 2
            a, b = (a, m) if model.predict(sym, m, mkt_gap) >= edge else (m, b)
        threshold, side = b, "at or above"
    tick = s.tick_size
    P = to_tick(threshold, tick, up=(side == "at or above"))
    gap_needed = (P / pc - 1) * 100
    if side == "at or below" and gap_needed < -5:      # needs a crash-sized gap: not a realistic rule
        return None
    stop = to_tick(P * (1 - s.day_stop_loss_pct / 100), tick, up=True)
    exp_at_p = model.predict(sym, P, mkt_gap)
    return {
        "ref_close": r2(pc), "open_condition": side, "max_open" if side == "at or below" else "min_open": P,
        "entry_limit": P, "stop_loss": stop, "target": None, "exit": "sell before the close (about 15:15)",
        "gap_needed_pct": r2(gap_needed), "expected_pct_flat_open": r2(e_flat),
        "expected_pct_at_limit": r2(exp_at_p), "net_after_costs_at_limit_pct": r2(exp_at_p - 2 * s.cost_pct_per_side),
        "rule": (f"Buy at the open only if it opens {side} Rs {P:,.2f} ({gap_needed:+.2f}% vs Rs {pc:,.2f}); "
                 f"stop Rs {stop:,.2f}; sell before the close."),
        "reason": (f"gap-reversal model expects {e_flat:+.2f}% open-to-close at a flat open"
                   f" (needs {edge:g}% before costs; a market that opens up helps)"),
    }


# --- main ---------------------------------------------------------------------------------

def market_hours(now: datetime) -> bool:
    """True while PSX is trading (prices on company pages are then intraday, not closes)."""
    t = now.hour * 60 + now.minute
    return now.weekday() < 5 and 9 * 60 + 15 <= t < 16 * 60 + 30


def add_snapshots(s, hist, symbols):
    """Append each stock's closing snapshot (company page) for days the Market Summary file doesn't
    have yet, so a late-published summary doesn't leave the day model a day behind."""
    import pandas as pd
    from sqlalchemy import select
    if hist.empty:
        return hist
    last = max(hist["date"])
    e = eb.engine(s)
    PS = e.db.PriceSnapshot
    stmt = select(PS.symbol, PS.date, PS.open, PS.high, PS.low, PS.close, PS.volume).where(
        PS.date > last, PS.symbol.in_(symbols))
    with e.db.get_engine().connect() as con:
        snap = pd.read_sql(stmt, con)
    snap = snap.dropna(subset=["open", "high", "low", "close"])
    if snap.empty:
        return hist
    snap["date"] = pd.to_datetime(snap["date"]).dt.date
    log.info("Market Summary not out yet for %s; using %d closing snapshots from company pages",
             sorted(set(snap.date)), len(snap))
    return pd.concat([hist, snap], ignore_index=True).sort_values(["symbol", "date"]).reset_index(drop=True)


def build(s, fetch: bool) -> dict:
    t0 = _time.monotonic()
    uni = eb.universe(s)
    all_syms = sorted({x for v in uni.values() for x in v})
    log.info("Universe: %d sectors, %d stocks", len(uni), len(all_syms))
    fetch_note = "skipped (--no-fetch)"
    if fetch:
        def prog(i, n, msg):
            if i == n or i % 50 == 0:
                log.info("%s/%s %s", i, n, msg)
        fetch_note = eb.refresh(s, all_syms, reports=False, progress=prog)
        log.info("Fetch: %s", fetch_note)

    sigs = eb.signals(s, uni)
    hist = add_snapshots(s, eb.history(s, all_syms, days=420), all_syms)
    data_date = max(hist["date"]) if not hist.empty else max((g.price_date for g in sigs if g.price_date), default=None)
    if data_date is None:
        raise SystemExit("No price data stored: run without --no-fetch first")
    for_day = next_trading_day(data_date)
    # The official Market Summary close wins over a company-page snapshot of the same or an older day
    # (a snapshot taken during the session is an intraday price).
    from dataclasses import replace
    closes = {r.symbol: (r.date, float(r.close)) for r in hist.groupby("symbol").tail(1).itertuples()}
    sigs = [replace(g, price=closes[g.symbol][1], price_date=closes[g.symbol][0])
            if g.symbol in closes and (g.price_date is None or closes[g.symbol][0] >= g.price_date) else g
            for g in sigs]

    model = daymodel.train(hist, s.day_min_traded_value, cost=2 * s.cost_pct_per_side, min_edge=s.day_model_min_edge)
    paused, model_info = False, None
    if model is not None:
        r = model.recent
        paused = r.get("trades", 0) >= 15 and (r.get("avg_net") or 0) < 0
        model_info = {"fitted_on_stock_days": model.trained_on, "last_day": str(model.last_day),
                      "recent_out_of_sample": {k: r.get(k) for k in ("days", "trades", "avg_net", "win_rate")},
                      "paused": paused, "summary": daymodel.describe(model)}
        log.info(daymodel.describe(model))

    sectors: dict[str, list[dict]] = {}
    n_swing = n_day = 0
    for g in sorted(sigs, key=lambda g: (g.sector, -g.composite)):
        sw = swing_plan(g, s, for_day) if g.price else None
        dy = day_rule(model, g.symbol, s) if (model is not None and not paused) else None
        if not sw and not dy:
            continue
        n_swing += bool(sw)
        n_day += bool(dy)
        t = g.tech
        sectors.setdefault(g.sector, []).append({
            "symbol": g.symbol, "name": g.name, "sector": g.sector,
            "last_close": r2(g.price), "data_date": str(g.price_date) if g.price_date else None,
            "rating": g.action, "score": r2(g.composite),
            "fair_value": r2(g.fair_value), "upside_pct": r2(g.upside_pct),
            "daily_vol_pct": r2(g.daily_vol_pct), "avg_traded_value": r2(g.traded_value),
            "rsi14": r2(t.rsi14) if t else None, "sma50": r2(t.sma50) if t else None,
            "swing": sw, "day": dy,
        })

    now = datetime.now(PKT)
    return {
        "schema": SCHEMA,
        "generated_at": now.isoformat(timespec="seconds"),
        "data_date": str(data_date),
        "for_trading_day": str(for_day),
        "stale": data_date < now.date() and now.weekday() < 5 and now.hour >= 17,
        "cost_pct_per_side": s.cost_pct_per_side,
        "round_trip_cost_pct": 2 * s.cost_pct_per_side,
        "day_rule": {"min_edge_pct_before_costs": s.day_model_min_edge, "market_gap_assumed_pct": 0.0,
                     "stop_loss_pct": s.day_stop_loss_pct, "min_traded_value": s.day_min_traded_value,
                     "model": model_info,
                     "priority": ("If several stocks meet their rule at the open, prefer the one that opened "
                                  "furthest below its limit: the model's expectation rises the lower it opens."),
                     "note": ("Study (walk-forward): the model's top pick, bought at the open and held to the close, "
                              "averaged about +0.9% per trade after 0.5% costs; paying 0.5% above the open cut it to "
                              "about +0.5%. The edge weakened in Nov/Dec 2026. Do not chase above the limit.")},
        "swing_rule": {"stop_loss_pct": s.stop_loss_pct, "stop_vol_multiple": s.stop_vol_multiple,
                       "take_profit": s.take_profit, "limit_slippage_pct": s.limit_slippage_pct},
        "counts": {"universe": len(all_syms), "swing": n_swing, "day": n_day, "sectors": len(sectors)},
        "sectors_scored": sorted(uni),
        "sectors": dict(sorted(sectors.items())),
        "fetch": fetch_note,
        "runtime_s": round(_time.monotonic() - t0, 1),
        "disclaimer": ("Rules-based suggestions generated automatically from public PSX data. Not investment advice. "
                       "Prices can gap and stops may not fill at the stop price. Place any order yourself."),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--no-fetch", action="store_true", help="don't download; use the stored data")
    ap.add_argument("--allow-intraday", action="store_true", help="fetch even while the market is open")
    ap.add_argument("--env", default=str(ROOT / "pilot.env"))
    ap.add_argument("--out", default=str(ROOT / "data" / "latest.json"))
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if not a.no_fetch and market_hours(datetime.now(PKT)) and not a.allow_intraday:
        msg = ("Skipped: PSX is still trading (09:15-16:30 PKT), so company-page prices are intraday, not closes. "
               "Nothing was changed. Run after 16:30, or tick allow_intraday / pass --allow-intraday.")
        log.warning(msg)
        if os.getenv("GITHUB_ACTIONS"):
            print(f"::notice title=Picks not updated::{msg}")   # shows on the run page; the run stays green
        return 0
    supa.load_local_env(ROOT / ".env.local")      # DATABASE_URL for runs on your PC (git-ignored file)
    supa.normalize_db_url()
    s = load_settings(Path(a.env))
    db_engine = eb.engine(s).db.get_engine()
    log.info("Database: %s", "Supabase (PostgreSQL)" if supa.is_postgres(db_engine) else "local SQLite file")
    supa.secure(db_engine)
    out = build(s, fetch=not a.no_fetch)
    supa.save_picks(db_engine, out)
    path = Path(a.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(out, indent=1, ensure_ascii=False)
    path.write_text(text, encoding="utf-8")
    archive = path.parent / "archive" / f"{out['data_date']}.json"
    archive.parent.mkdir(exist_ok=True)
    archive.write_text(text, encoding="utf-8")
    log.info("Wrote %s: data %s for %s, %d swing / %d day suggestions in %d sectors",
             path, out["data_date"], out["for_trading_day"], out["counts"]["swing"], out["counts"]["day"],
             out["counts"]["sectors"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
