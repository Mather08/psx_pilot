"""UI-free portfolio planning core used by the FastAPI backend (and its tests).

Everything here works on plain dicts / DataFrames: industry grouping, per-industry scoring
(cached per data version), building the multi-industry plan, the JSON snapshot that is saved,
and the saved-vs-current comparison.
"""
from __future__ import annotations

import threading
from datetime import datetime

import pandas as pd

import analytics as an
import config
import database as db
import planner

DEFAULT_INDUSTRIES = ["FERTILIZER", "REFINERY", "CEMENT", "STEEL"]

DEFAULT_PARAMS = {
    "inds": DEFAULT_INDUSTRIES, "budget": 100_000.0, "horizon": "1 year", "months": 12,
    "profile": "Balanced", "objective": "Balanced", "picks": 2, "split": "Equal",
    "mos": config.MARGIN_OF_SAFETY, "custom": {}, "min_tv": 1e6, "min_mcap": 0.0, "max_age": 30,
    "require_div": False, "redistribute": True, "skip_problem": True, "include": [], "exclude": [],
}


def normalize_params(params: dict) -> dict:
    """Fill defaults and derive ``months`` from ``horizon`` so any client can send a subset."""
    p = {**DEFAULT_PARAMS, **{k: v for k, v in (params or {}).items() if v is not None}}
    if p["horizon"] not in planner.HORIZONS:
        p["horizon"] = DEFAULT_PARAMS["horizon"]
    p["months"] = planner.HORIZONS[p["horizon"]]
    p["include"], p["exclude"] = list(p["include"]), list(p["exclude"])
    p["custom"] = {k: float(v or 0) for k, v in (p["custom"] or {}).items()}
    p["budget"], p["mos"] = float(p["budget"]), float(p["mos"])
    p["picks"], p["max_age"] = int(p["picks"]), int(p["max_age"])
    return p


def plan_title(params: dict) -> str:
    return (f"Rs {params['budget']:,.0f} over {params['horizon']} · {params['profile']} · "
            f"{params['objective']} objective")


def industry_map(companies: pd.DataFrame) -> dict[str, list[str]]:
    """Industry -> ordinary-share symbols. PSX sectors plus virtual groups like STEEL."""
    ok = companies[~companies.name.fillna("").str.contains(config.NON_ORDINARY_PATTERN, case=False,
                                                            regex=True)]
    groups = {s: sorted(g.symbol) for s, g in ok.dropna(subset=["sector"]).groupby("sector")}
    for name, spec in config.INDUSTRY_GROUPS.items():
        sub = ok[(ok.sector == spec["sector"])
                 & ok.name.fillna("").str.contains(spec["pattern"], case=False, regex=True)]
        groups[name] = sorted(sub.symbol)
    return dict(sorted(groups.items()))


# --- Cached per-industry analysis -----------------------------------------------------------
_cache: dict[tuple, tuple[pd.DataFrame, list[an.Recommendation]]] = {}
_cache_lock = threading.Lock()
_MAX_CACHE = 256


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def analyse_industry(symbols: tuple[str, ...], weights: tuple[tuple[str, float], ...], mos: float,
                     version: int = 0) -> tuple[pd.DataFrame, list[an.Recommendation]]:
    """Score one industry against its own peers (cached per inputs and data version)."""
    key = (symbols, weights, round(mos, 4), version)
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    syms = list(symbols)
    comps = db.get_companies().query("symbol in @syms")
    fin, prices = db.get_financials(syms), db.get_prices(syms)
    have = set(fin.symbol) | set(prices.symbol)
    if not have:
        result: tuple[pd.DataFrame, list] = (pd.DataFrame(), [])
    else:
        divs = db.get_dividends(syms) if db.dividends_loaded() else None
        m = an.build_metrics(comps[comps.symbol.isin(have)], fin, db.get_ratios(syms), prices,
                             db.get_manual_fundamentals(syms), dividends=divs,
                             balance_sheets=db.latest_balance_sheets(syms))
        scored = an.score_peers(m, dict(weights))
        recs = an.recommend(scored, db.get_announcements(syms, limit=2000), margin_of_safety=mos)
        rdf = an.recommendations_frame(recs)
        scored = scored.merge(rdf[["symbol", "action", "fair_value", "upside_pct", "entry_price"]],
                              on="symbol")
        result = (scored, recs)
    with _cache_lock:
        if len(_cache) >= _MAX_CACHE:
            _cache.clear()
        _cache[key] = result
    return result


def universe_symbols(params: dict, companies: pd.DataFrame,
                     groups: dict[str, list[str]]) -> dict[str, list[str]]:
    """Industry -> symbols to score; each symbol in one industry only, flagged names skipped."""
    universe_syms: dict[str, list[str]] = {}
    taken: set[str] = set()
    if params.get("skip_problem", True):
        flagged = companies[companies.name.fillna("").str.contains(config.PROBLEM_STATUS_PATTERN,
                                                                   case=False, regex=True)]
        taken |= set(flagged.symbol)  # pre-mark as taken so they are never added
    for ind in sorted(params["inds"], key=lambda i: i not in config.INDUSTRY_GROUPS):
        syms = [s for s in groups.get(ind, []) if s not in taken]
        universe_syms[ind] = syms
        taken |= set(syms)
    return universe_syms


def compute_plan(params: dict, companies: pd.DataFrame | None = None, version: int = 0):
    """Score every chosen industry with current data and build the portfolio plan.

    Returns (portfolio_plan | None, universe, all_symbols).
    """
    params = normalize_params(params)
    companies = db.get_companies() if companies is None else companies
    groups = industry_map(companies)
    universe_syms = universe_symbols(params, companies, groups)
    all_syms = sorted({s for syms in universe_syms.values() for s in syms})
    weights = tuple(planner.OBJECTIVES[params["objective"]].items())
    universe = {}
    for ind, syms in universe_syms.items():
        scored, recs = analyse_industry(tuple(syms), weights, params["mos"], version)
        if recs:
            universe[ind] = (scored, recs)
    if not universe:
        return None, universe, all_syms
    pp = planner.build_portfolio(
        universe, params["budget"], params["months"], params["profile"], params["picks"],
        params["split"], params["custom"], min_traded_value=params["min_tv"],
        min_market_cap=params["min_mcap"], require_dividend=params["require_div"],
        max_price_age_days=params["max_age"], exclude=tuple(params["exclude"]),
        include=tuple(params["include"]), redistribute=params["redistribute"])
    return pp, universe, all_syms


def plan_snapshot(pp: planner.PortfolioPlan, params: dict) -> dict:
    """Compact, JSON-friendly record of a computed plan for saving."""
    plan = pp.plan
    alloc = plan.allocations
    end = plan.trajectory.iloc[-1] if not plan.trajectory.empty else None
    keep_a = ["sector", "symbol", "name", "action", "entry_status", "amount", "est_shares",
              "avg_buy_price", "price", "fair_value", "upside_from_avg", "est_dividends"]
    keep_t = ["date", "sector", "symbol", "amount", "limit_price", "est_shares", "condition", "reason"]
    tr = plan.tranches.assign(date=pd.to_datetime(plan.tranches.date).dt.strftime("%Y-%m-%d")) \
        if not plan.tranches.empty else plan.tranches
    return {
        "saved_at": datetime.now().isoformat(timespec="minutes"),
        "price_date": str(db.get_prices(list(alloc.symbol)).date.max().date())
        if not alloc.empty else None,
        "kpis": {
            "budget": params["budget"],
            "invested": float(tr.amount.sum()) if not tr.empty else 0.0,
            "stocks": int(len(alloc)),
            "est_dividends": float(alloc.est_dividends.sum()) if not alloc.empty else 0.0,
            **({k: float(end[k]) for k in ("Capital deployed", "Bear", "Base", "Bull")}
               if end is not None else {}),
        },
        "allocations": alloc[[c for c in keep_a if c in alloc]].to_dict("records") if not alloc.empty else [],
        "tranches": tr[[c for c in keep_t if c in tr]].to_dict("records") if not tr.empty else [],
        "sector_alloc": pp.sector_alloc.to_dict("records"),
    }


def diff(saved: pd.DataFrame, live: pd.DataFrame) -> pd.DataFrame:
    """Per-stock comparison of saved vs recomputed allocation."""
    s = saved.set_index("symbol")[["amount"]].rename(columns={"amount": "saved_amount"}) \
        if not saved.empty else pd.DataFrame(columns=["saved_amount"])
    l = live.set_index("symbol")[["amount", "price", "action"]].rename(
        columns={"amount": "current_amount", "price": "price_now", "action": "rating_now"}) \
        if not live.empty else pd.DataFrame(columns=["current_amount", "price_now", "rating_now"])
    d = s.join(l, how="outer")
    if not saved.empty and "price" in saved:
        d = d.join(saved.set_index("symbol")[["price"]].rename(columns={"price": "price_saved"}))
    d["change"] = d.current_amount.fillna(0) - d.saved_amount.fillna(0)
    # Ignore noise: shifts under 1% of the saved amount or Rs 1,000 count as unchanged.
    d["status"] = [("➕ new pick" if pd.isna(a) else "➖ dropped" if pd.isna(b) else
                    "↔ unchanged" if abs(c) < max(1000.0, 0.01 * a) else ("⬆ more" if c > 0 else "⬇ less"))
                   for a, b, c in zip(d.saved_amount, d.current_amount, d.change)]
    if "price_saved" in d:
        d["price_move"] = (d.price_now / d.price_saved - 1) * 100
    return d.reset_index().rename(columns={"index": "symbol"})


def buy_windows(plan: planner.Plan, recs: list[an.Recommendation]) -> list[dict]:
    """Per selected stock: when to start buying and which catalyst windows the schedule uses."""
    alloc, tr = plan.allocations, plan.tranches
    if alloc.empty:
        return []
    picked = set(alloc.symbol)
    rows = []
    for r in recs:
        if r.symbol not in picked:
            continue
        sym_tr = tr[tr.symbol == r.symbol]
        if sym_tr.empty:
            continue
        first = sym_tr.iloc[0]
        entry = f"Rs {r.entry_price:,.2f}" if r.entry_price else "–"
        when = {"in_zone": f"Now – start with Rs {first.amount:,.0f}",
                "near": f"From {pd.Timestamp(first.date):%d %b} on dips toward {entry}",
                "wait": f"Only on a pullback to ≤ {entry}"}.get(r.entry_status, "–")
        cats = []
        if r.book_closure_date and sym_tr.reason.str.contains("book closure").any():
            cats.append(f"before {r.book_closure_date:%d %b} book closure")
        if r.next_results_date and sym_tr.reason.str.contains("After results").any():
            cats.append(f"after results ≈ {r.next_results_date:%d %b}")
        rows.append({"symbol": r.symbol, "best_time": when,
                     "catalysts": ", ".join(cats) or "–", "horizon": r.horizon})
    return rows
