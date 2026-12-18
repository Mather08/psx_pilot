"""UI-free sector analysis: one call returns everything the Sector analysis screens show.

Used by the FastAPI backend to build the Sector analysis screens for the selected
companies (peer scores, recommendations, financials, prices, dividends, balance sheets,
announcements).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

import analytics as an
import config
import database as db

SCORED_COLS = [
    "symbol", "name", "rank", "action", "composite", "coverage", *config.DEFAULT_WEIGHTS,
    "price", "price_date", "eps_ttm", "pe_ttm", "pb", "peg", "bvps", "net_margin", "gross_margin",
    "roe", "eps_growth", "sales_growth", "debt_to_equity", "margin_volatility", "profitable_ratio",
    "range_position", "dps", "dividend_yield", "payout_ratio", "dividend_years", "bonus_pct_ttm",
    "last_dividend", "next_book_closure", "next_book_closure_to", "next_dps", "dividend_source",
    "fair_value", "upside_pct", "entry_price", "market_cap", "week52_low", "week52_high",
    "ytd_change_pct", "balance_source", "total_equity", "cash",
]


@dataclass
class SectorAnalysis:
    symbols: list[str]
    loaded: list[str]
    missing: list[str]
    periods: list[str]
    period: str | None
    scored: pd.DataFrame
    recs: list[an.Recommendation]
    companies: pd.DataFrame
    annual: pd.DataFrame
    quarterly: pd.DataFrame
    period_table: pd.DataFrame
    ratios: pd.DataFrame
    prices: pd.DataFrame
    dividends: pd.DataFrame
    dividends_by_fy: pd.DataFrame
    balance_sheets: pd.DataFrame
    manual: pd.DataFrame
    announcements: pd.DataFrame
    dividends_loaded: bool = False
    peer_median_pe: float | None = None
    notes: list[str] = field(default_factory=list)


def analyse(symbols: list[str], weights: dict[str, float] | None = None,
            mos: float = config.MARGIN_OF_SAFETY, period: str | None = None) -> SectorAnalysis:
    syms = sorted({s.upper() for s in symbols})
    comps = db.get_companies().query("symbol in @syms")
    fin, prices = db.get_financials(syms), db.get_prices(syms)
    loaded = sorted(set(fin.symbol) | set(prices.symbol))
    missing = [s for s in syms if s not in loaded]
    periods = an.available_periods(fin)
    if period not in periods:
        period = periods[0] if periods else None
    fy_filter = None
    if period:
        fy_filter, q = an.parse_period(period)
        if q:  # a quarter of FY N sits in a year whose last full annual report is FY N-1
            fy_filter -= 1

    div_loaded = db.dividends_loaded()
    divs = db.get_dividends(syms)
    manual = db.get_manual_fundamentals(syms)
    ann = db.get_announcements(syms, limit=500)
    ratios = db.get_ratios(syms)
    empty = pd.DataFrame()
    if not loaded:
        return SectorAnalysis(syms, [], missing, periods, period, empty, [], comps, empty, empty,
                              empty, ratios, prices, divs, empty, empty, manual, ann, div_loaded,
                              notes=["No stored data for these companies yet – refresh data."])

    metrics = an.build_metrics(comps[comps.symbol.isin(loaded)], fin, ratios, prices, manual,
                               fiscal_year=fy_filter, dividends=divs if div_loaded else None,
                               balance_sheets=db.latest_balance_sheets(syms))
    scored = an.score_peers(metrics, weights or config.DEFAULT_WEIGHTS)
    recs = an.recommend(scored, ann, margin_of_safety=mos)
    rdf = an.recommendations_frame(recs)
    scored = scored.merge(rdf[["symbol", "action", "fair_value", "upside_pct", "entry_price"]], on="symbol")
    for c in SCORED_COLS:
        if c not in scored:
            scored[c] = np.nan
    pes = scored.pe_ttm[scored.pe_ttm > 0]

    annual = fin[fin.period_type == "annual"].sort_values(["symbol", "fiscal_year"])
    quarterly = an.complete_quarters(fin)
    if not quarterly.empty:
        quarterly = quarterly.assign(derived=quarterly.get("derived", 0).fillna(0).astype(int))
    hist = divs.copy()
    if not hist.empty:
        hist["type"] = np.where(hist.kind == "B", "Bonus", np.where(hist.tag.eq("F"), "Final", "Interim"))

    notes = []
    if missing:
        notes.append(f"No stored data yet for {', '.join(missing)} – refresh data to fetch them.")
    no_bs = scored[scored.pb.isna()].symbol.tolist()
    if no_bs:
        notes.append(f"No balance sheet yet for {', '.join(no_bs)} (P/B, ROE and Debt/Equity missing). "
                     "Refresh data to read their latest report, or enter figures under Data → Balance sheet.")
    return SectorAnalysis(
        symbols=syms, loaded=loaded, missing=missing, periods=periods, period=period,
        scored=scored[SCORED_COLS + [c for c in scored if c.startswith("s_")]],
        recs=recs, companies=comps[["symbol", "name", "sector"]],
        annual=annual[["symbol", "fiscal_year", "period_label", "sales", "profit_after_tax", "eps"]],
        quarterly=quarterly[["symbol", "fiscal_year", "quarter", "period_label", "sales",
                             "profit_after_tax", "eps", "derived"]] if not quarterly.empty else quarterly,
        period_table=an.period_table(fin, period) if period else empty,
        ratios=ratios[["symbol", "fiscal_year", "gross_margin", "net_margin", "eps_growth", "peg"]]
        if not ratios.empty else ratios,
        prices=prices[["symbol", "date", "open", "high", "low", "close", "ldcp", "volume", "pe_ttm",
                       "market_cap", "week52_low", "week52_high", "ytd_change_pct", "free_float_pct"]]
        if not prices.empty else prices,
        dividends=hist, dividends_by_fy=an.dividends_by_fy(divs),
        balance_sheets=db.get_balance_sheets(syms), manual=manual, announcements=ann,
        dividends_loaded=div_loaded, peer_median_pe=float(pes.median()) if len(pes) else None,
        notes=notes,
    )
