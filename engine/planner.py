"""Investment plan engine: turns recommendations into a staged, dated buying plan.

Given a budget, a horizon (1 month … 2 years) and a risk profile, the planner:
  1. picks eligible stocks (Buy always; Hold with positive upside for Balanced/Aggressive),
  2. sizes positions by conviction (score × upside × how close the price is to entry),
     capped per stock, keeping a cash reserve,
  3. splits each position into dated tranches (dollar-cost averaging) with limit prices,
  4. moves tranches onto catalysts: before a dividend book closure (to be entitled) and
     a few days after the next results (to buy with fresh numbers),
  5. projects an illustrative value trajectory under bear / base / bull scenarios.

Everything here is rules-based arithmetic on the app's own estimates – a planning aid,
not a forecast of prices.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date

import numpy as np
import pandas as pd
from pandas.tseries.offsets import BDay

from analytics import Recommendation

HORIZONS = {"1 month": 1, "3 months (quarter)": 3, "6 months (half year)": 6,
            "1 year": 12, "2 years": 24}
TRANCHES_BY_MONTHS = {1: 2, 3: 3, 6: 4, 12: 6, 24: 8}

PROFILES = {
    "Conservative": {"max_weight": 0.25, "cash_reserve": 0.25, "include_hold": False,
                     "help": "Buy-rated stocks only, max 25% per stock, keeps 25% in cash."},
    "Balanced": {"max_weight": 0.35, "cash_reserve": 0.10, "include_hold": True,
                 "help": "Buy-rated plus Hold-rated stocks with upside, max 35% per stock, 10% cash."},
    "Aggressive": {"max_weight": 0.50, "cash_reserve": 0.0, "include_hold": True,
                   "help": "Buy and Hold-with-upside, up to 50% in one stock, fully invested."},
}
STATUS_BOOST = {"in_zone": 1.25, "near": 1.0, "wait": 0.6, "na": 0.0}
MAX_PROJECTED_UPSIDE = 0.50  # trajectory never assumes more than +50% re-rating per stock
SCENARIOS = {  # months for the price gap to fair value to close by ~63% (None = never)
    "Bull": {"tau": 6, "drift": 0.0},
    "Base": {"tau": 12, "drift": 0.0},
    "Bear": {"tau": None, "drift": -0.10},  # no re-rating, -10% a year
}


@dataclass
class Plan:
    allocations: pd.DataFrame
    tranches: pd.DataFrame
    trajectory: pd.DataFrame
    events: pd.DataFrame
    cash_reserve: float
    unallocated: float
    notes: list[str] = field(default_factory=list)


def _bday(d: date | pd.Timestamp, offset: int = 0) -> date:
    ts = pd.Timestamp(d)
    if ts.weekday() >= 5:
        ts += BDay(1)
    return (ts + BDay(offset)).date() if offset else ts.date()


def _cap_weights(w: pd.Series, cap: float) -> pd.Series:
    """Normalise to 1 and cap each weight; the excess is redistributed (or left as cash)."""
    w = w / w.sum()
    for _ in range(20):
        over = w > cap + 1e-9
        if not over.any():
            break
        excess = (w[over] - cap).sum()
        w[over] = cap
        under = ~over & (w > 0)
        if not under.any():
            break
        w[under] += excess * w[under] / w[under].sum()
    return w.clip(upper=cap)


def eligible(recs: list[Recommendation], include_hold: bool) -> list[Recommendation]:
    out = []
    for r in recs:
        if not r.price or not r.entry_price or r.entry_status == "na":
            continue
        if r.action == "Buy" or (include_hold and r.action == "Hold" and (r.upside_pct or 0) > 0):
            out.append(r)
    return out


def conviction(r: Recommendation) -> float:
    """Ranking/sizing score: composite × capped upside × how close the price is to entry."""
    return (r.composite / 100 * (1 + min(max(r.upside_pct or 0, 0), 50) / 100)
            * STATUS_BOOST[r.entry_status])


def rank_candidates(recs: list[Recommendation], include_hold: bool) -> list[Recommendation]:
    return sorted(eligible(recs, include_hold), key=conviction, reverse=True)


def _empty_plan(budget: float, note: str) -> Plan:
    empty = pd.DataFrame()
    return Plan(empty, empty, empty, empty, budget, 0.0, [note])


def build_plan(recs: list[Recommendation], scored: pd.DataFrame, budget: float, months: int,
               profile: str = "Balanced", today: date | None = None,
               max_positions: int = 5) -> Plan:
    prof = PROFILES[profile]
    picks = rank_candidates(recs, prof["include_hold"])[:max_positions]
    if not picks:
        return _empty_plan(budget, "No stock qualifies under this profile: none is rated Buy"
                           + (" or Hold with upside" if prof["include_hold"] else "")
                           + ". Try a broader selection, the Balanced/Aggressive profile, or a lower "
                             "margin of safety.")
    return plan_for_picks(picks, scored, budget, months, profile, today)


def plan_for_picks(picks: list[Recommendation], scored: pd.DataFrame, budget: float, months: int,
                   profile: str = "Balanced", today: date | None = None,
                   max_weight: float | None = None) -> Plan:
    """Size, schedule and project a plan for an already-chosen list of stocks.

    ``max_weight`` caps each stock as a share of *this* budget (defaults to the profile cap).
    """
    today = today or date.today()
    prof = PROFILES[profile]
    end = (pd.Timestamp(today) + pd.DateOffset(months=months)).date()
    notes: list[str] = []
    conv = pd.Series({r.symbol: conviction(r) for r in picks})
    if conv.sum() <= 0:
        conv[:] = 1.0
    weights = _cap_weights(conv, prof["max_weight"] if max_weight is None else max_weight)
    investable = budget * (1 - prof["cash_reserve"])
    unallocated = investable * (1 - weights.sum())
    dps = scored.set_index("symbol")["dps"] if "dps" in scored else pd.Series(dtype=float)

    n = TRANCHES_BY_MONTHS.get(months, max(2, months // 2))
    step_days = (pd.Timestamp(end) - pd.Timestamp(today)).days / n
    base_dates = [_bday(pd.Timestamp(today) + pd.Timedelta(days=round(i * step_days))) for i in range(n)]

    tranches, events, alloc_rows = [], [], []
    for r in picks:
        amount = investable * weights[r.symbol]
        price, entry = r.price, r.entry_price
        # Split and price the tranches according to where the price sits vs the entry zone.
        if r.entry_status == "in_zone":
            shares = [0.4] + [0.6 / (n - 1)] * (n - 1) if n > 1 else [1.0]
            limits = [price] + [min(price, entry)] * (n - 1)
            conds = ["At market (already in entry zone)"] + ["Limit order"] * (n - 1)
        elif r.entry_status == "near":
            shares = [1 / n] * n
            limits = list(np.linspace(min(price * 0.99, price), entry, n))
            conds = ["Limit order (laddered toward entry)"] * n
        else:  # wait: only buy on a pullback
            shares = [1 / n] * n
            limits = list(np.linspace(entry, entry * 0.95, n))
            conds = ["Only if price falls to limit"] * n
        dates = list(base_dates)
        reasons = ["Scheduled instalment"] * n
        if r.entry_status == "in_zone":
            reasons[0] = "Start position – price already in entry zone"

        # Catalyst alignment (only events inside the horizon).
        if r.book_closure_date and today < r.book_closure_date <= end and r.entry_status != "wait":
            d = _bday(r.book_closure_date, -3)
            if d >= today:
                i = min(range(n), key=lambda k: abs((pd.Timestamp(dates[k]) - pd.Timestamp(d)).days))
                dates[i], reasons[i] = d, "Before dividend book closure – to be entitled"
            events.append({"date": r.book_closure_date, "symbol": r.symbol, "event": "Book closure"})
        if r.next_results_date and today < r.next_results_date <= end:
            d = _bday(r.next_results_date, 3)
            if d <= end:
                later = [k for k in range(n) if reasons[k] == "Scheduled instalment"]
                if later:
                    i = min(later, key=lambda k: abs((pd.Timestamp(dates[k]) - pd.Timestamp(d)).days))
                    dates[i], reasons[i] = d, "After results – re-check numbers, then buy"
            events.append({"date": r.next_results_date, "symbol": r.symbol, "event": "Results (est.)"})

        for d, sh, lim, cond, why in zip(dates, shares, limits, conds, reasons):
            amt = amount * sh
            tranches.append({"date": d, "symbol": r.symbol, "amount": amt, "limit_price": lim,
                             "est_shares": math.floor(amt / lim) if lim else 0,
                             "condition": cond, "reason": why, "status": r.entry_status})

        lots = [t for t in tranches if t["symbol"] == r.symbol]
        tot_sh = sum(t["est_shares"] for t in lots)
        avg_px = sum(t["est_shares"] * t["limit_price"] for t in lots) / tot_sh if tot_sh else np.nan
        d_ttm = dps.get(r.symbol, np.nan)
        alloc_rows.append({
            "symbol": r.symbol, "name": r.name, "action": r.action, "entry_status": r.entry_status,
            "weight": weights[r.symbol] * (1 - prof["cash_reserve"]), "amount": amount,
            "est_shares": tot_sh, "avg_buy_price": avg_px, "price": price, "entry_price": entry,
            "fair_value": r.fair_value,
            "upside_from_avg": (r.fair_value / avg_px - 1) * 100 if r.fair_value and avg_px else np.nan,
            "est_dividends": (tot_sh * d_ttm * months / 12) if pd.notna(d_ttm) else np.nan,
        })

    tr = pd.DataFrame(tranches).sort_values(["date", "symbol"]).reset_index(drop=True)
    alloc = pd.DataFrame(alloc_rows).sort_values("amount", ascending=False).reset_index(drop=True)
    ev = pd.DataFrame(events, columns=["date", "symbol", "event"])
    traj = project_trajectory(tr, {r.symbol: r for r in picks}, dps, today, end, budget)
    if (tr.status == "wait").any():
        notes.append("Some tranches only fill if the price falls to the limit. If they don't fill, "
                     "that money stays in cash – the trajectory assumes all tranches fill.")
    if unallocated > 1:
        notes.append(f"Per-stock caps leave Rs {unallocated:,.0f} unallocated; add more companies "
                     "or pick a profile with a higher cap to deploy it.")
    return Plan(alloc, tr, traj, ev, budget * prof["cash_reserve"], unallocated, notes)


def project_trajectory(tranches: pd.DataFrame, recs: dict[str, Recommendation], dps: pd.Series,
                       start: date, end: date, budget: float) -> pd.DataFrame:
    """Illustrative portfolio value over time (weekly) per scenario, assuming tranches fill."""
    days = pd.date_range(pd.Timestamp(start), pd.Timestamp(end), freq="W-FRI")
    days = days.union([pd.Timestamp(start), pd.Timestamp(end)])
    rows = []
    for d in days:
        deployed = tranches[pd.to_datetime(tranches.date) <= d]
        invested = deployed.amount.sum()
        row = {"date": d, "Capital deployed": invested, "Cash": budget - invested}
        for name, sc in SCENARIOS.items():
            value = 0.0
            for t in deployed.itertuples():
                rec = recs[t.symbol]
                held_m = max((d - pd.Timestamp(t.date)).days, 0) / 30.44
                px = t.limit_price
                if sc["tau"] and rec.fair_value:
                    target = min(rec.fair_value, px * (1 + MAX_PROJECTED_UPSIDE))
                    px = px + (target - px) * (1 - math.exp(-held_m / sc["tau"]))
                px *= 1 + sc["drift"] * held_m / 12
                div = t.est_shares * (dps.get(t.symbol, 0) or 0) * held_m / 12
                value += t.est_shares * px + div
            row[name] = value
        rows.append(row)
    return pd.DataFrame(rows)


# --- Multi-industry portfolio ------------------------------------------------------------------
OBJECTIVES = {
    "Balanced": {"Valuation": 0.30, "Profitability": 0.25, "Growth": 0.15,
                 "Financial Health": 0.15, "Dividend": 0.15},
    "Value": {"Valuation": 0.45, "Profitability": 0.20, "Growth": 0.10,
              "Financial Health": 0.15, "Dividend": 0.10},
    "Income": {"Valuation": 0.20, "Profitability": 0.15, "Growth": 0.05,
               "Financial Health": 0.20, "Dividend": 0.40},
    "Growth": {"Valuation": 0.15, "Profitability": 0.25, "Growth": 0.40,
               "Financial Health": 0.10, "Dividend": 0.10},
}
OBJECTIVE_HELP = {
    "Balanced": "Even mix of value, quality, growth and dividends (the app's default weights).",
    "Value": "Favours cheap stocks – low P/E, P/B and PEG versus industry peers.",
    "Income": "Favours steady dividend payers with healthy, stable earnings.",
    "Growth": "Favours fast EPS and sales growth with good margins.",
}
SPLITS = {
    "Equal": "Same budget for every industry that has at least one qualifying stock.",
    "By opportunity": "More money to industries whose best picks have higher scores and upside.",
    "Custom": "You set the % for each industry.",
}


@dataclass
class PortfolioPlan:
    plan: Plan
    sector_alloc: pd.DataFrame
    considered: pd.DataFrame
    notes: list[str] = field(default_factory=list)


def _exclusion_reason(r: Recommendation, row: pd.Series, eligible_syms: set[str], forced: bool,
                      prof: dict, today: date, f: dict) -> str | None:
    if r.symbol in f["exclude"]:
        return "Excluded by you"
    if not r.price:
        return "No price data"
    pdate = row.get("price_date")
    if pdate is not None and pd.notna(pdate) and \
            (today - pd.Timestamp(pdate).date()).days > f["max_price_age_days"]:
        return f"Stale price (last traded {pd.Timestamp(pdate):%d %b %Y})"
    tv = row.get("avg_traded_value")
    if f["min_traded_value"] and (pd.isna(tv) or tv < f["min_traded_value"]):
        return f"Low liquidity (≈ Rs {0 if pd.isna(tv) else tv / 1e6:,.1f}M traded/day)"
    mcap = row.get("market_cap")
    if f["min_market_cap"] and (pd.isna(mcap) or mcap < f["min_market_cap"]):
        return f"Market cap below minimum (Rs {0 if pd.isna(mcap) else mcap / 1e9:,.1f}B)"
    if f["require_dividend"] and not (pd.notna(row.get("dps")) and row.get("dps") > 0):
        return "No cash dividend in the last 12 months"
    if r.entry_status == "na":
        return "No fair-value estimate (loss-making or no earnings data)"
    if not forced and r.symbol not in eligible_syms:
        if r.action == "Watch":
            return "Rated Watch"
        if r.action == "Hold" and not prof["include_hold"]:
            return "Rated Hold – this profile buys Buy-rated stocks only"
        return "Hold without upside to fair value"
    return None


def build_portfolio(universe: dict[str, tuple[pd.DataFrame, list[Recommendation]]], budget: float,
                    months: int, profile: str = "Balanced", picks_per_sector: int = 2,
                    split: str = "Equal", custom_split: dict[str, float] | None = None, *,
                    min_traded_value: float = 0.0, min_market_cap: float = 0.0,
                    require_dividend: bool = False, max_price_age_days: int = 30,
                    exclude: tuple[str, ...] = (), include: tuple[str, ...] = (),
                    redistribute: bool = True, today: date | None = None) -> PortfolioPlan:
    """Pick the best stocks inside each industry and combine them into one dated plan.

    ``universe`` maps industry -> (scored peers, recommendations), each scored against its
    own industry so fair values use that industry's multiples.
    """
    today = today or date.today()
    prof = PROFILES[profile]
    filters = dict(exclude=set(exclude), min_traded_value=min_traded_value,
                   min_market_cap=min_market_cap, require_dividend=require_dividend,
                   max_price_age_days=max_price_age_days)
    notes: list[str] = []
    considered, sector_picks = [], {}

    for sector, (scored, recs) in universe.items():
        rows = scored.set_index("symbol")
        elig = {r.symbol for r in eligible(recs, prof["include_hold"])}
        ok: list[tuple[Recommendation, bool]] = []
        for r in sorted(recs, key=conviction, reverse=True):
            forced = r.symbol in include
            reason = _exclusion_reason(r, rows.loc[r.symbol], elig, forced, prof, today, filters)
            if reason is None:
                ok.append((r, forced))
            considered.append({"sector": sector, "symbol": r.symbol, "name": r.name,
                               "score": r.composite, "action": r.action,
                               "entry_status": r.entry_status, "upside_pct": r.upside_pct,
                               "dividend_yield": r.dividend_yield, "conviction": conviction(r),
                               "picked": False, "reason": reason})
        chosen = [r for r, f in ok if f] + [r for r, f in ok if not f]
        chosen = chosen[:max(picks_per_sector, sum(1 for _, f in ok if f))]
        sector_picks[sector] = chosen
        picked = {r.symbol for r in chosen}
        for c in considered:
            if c["sector"] == sector:
                if c["symbol"] in picked:
                    c["picked"] = True
                    c["reason"] = "Included by you" if c["symbol"] in include else "Selected"
                elif c["reason"] is None:
                    c["reason"] = f"Qualifies, but not in the top {picks_per_sector} of the industry"
        if not chosen:
            notes.append(f"{sector.title()}: no stock qualifies under the current profile and filters.")

    active = {s: p for s, p in sector_picks.items() if p}
    considered_df = pd.DataFrame(considered)
    if not active:
        return PortfolioPlan(_empty_plan(budget, "No stock qualifies in any selected industry. Try the "
                                         "Balanced or Aggressive profile, loosen the filters, or "
                                         "lower the margin of safety."),
                             pd.DataFrame(), considered_df, notes)

    if split == "By opportunity":
        raw = {s: float(np.mean([conviction(r) for r in p])) or 1e-6 for s, p in active.items()}
    elif split == "Custom":
        cs = custom_split or {}
        raw = {s: max(cs.get(s, 0.0), 0.0) for s in (active if redistribute else universe)}
        if sum(raw.values()) <= 0:
            raw = {s: 1.0 for s in active}
            notes.append("Custom split was all zero – used an equal split instead.")
    else:
        raw = {s: 1.0 for s in active}
    total = sum(raw.values())
    sector_budget = {s: budget * v / total for s, v in raw.items()}
    idle = sum(v for s, v in sector_budget.items() if s not in active)
    if idle > 1:
        notes.append(f"Rs {idle:,.0f} assigned to industries with no qualifying stock stays in cash "
                     "(turn on 'Redistribute' to reuse it).")

    plans: dict[str, Plan] = {}
    for s, picks in active.items():
        sb = sector_budget.get(s, 0.0)
        if sb <= 0:
            continue
        cap = min(1.0, prof["max_weight"] * budget / sb)  # profile cap applies to the whole portfolio
        plans[s] = plan_for_picks(picks, universe[s][0], sb, months, profile, today, max_weight=cap)

    alloc = pd.concat([p.allocations.assign(sector=s) for s, p in plans.items()], ignore_index=True)
    alloc["weight"] = alloc.amount / budget
    tranches = (pd.concat([p.tranches.assign(sector=s) for s, p in plans.items()], ignore_index=True)
                .sort_values(["date", "sector", "symbol"]).reset_index(drop=True))
    events = pd.concat([p.events for p in plans.values()], ignore_index=True)
    traj = (pd.concat([p.trajectory for p in plans.values()]).groupby("date", as_index=False).sum()
            .sort_values("date").reset_index(drop=True))
    traj["Cash"] += idle
    for p in plans.values():
        notes += [n for n in p.notes if n not in notes and not n.startswith("Per-stock caps")]
    unalloc = sum(p.unallocated for p in plans.values())
    if unalloc > 1:
        notes.append(f"Per-stock caps leave Rs {unalloc:,.0f} in cash. Allow more stocks per industry "
                     "or choose a profile with a higher per-stock cap to deploy it.")

    sector_alloc = pd.DataFrame([{
        "sector": s, "target_pct": sector_budget.get(s, 0) / budget, "budget": sector_budget.get(s, 0),
        "invested": plans[s].tranches.amount.sum() if s in plans else 0.0,
        "stocks": ", ".join(r.symbol for r in active.get(s, [])) or "–",
    } for s in universe])
    combined = Plan(alloc.sort_values("amount", ascending=False).reset_index(drop=True), tranches,
                    traj, events, sum(p.cash_reserve for p in plans.values()), unalloc, [])
    return PortfolioPlan(combined, sector_alloc, considered_df, notes)
