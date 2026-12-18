"""Analytics engine: KPI derivation, peer-relative factor scoring and recommendations.

All functions are pure pandas transforms over DataFrames returned by ``database``,
which keeps them easy to test and reuse from the API.

Scoring method
--------------
1. Each metric is converted to a 0–100 percentile rank within the selected peers
   (inverted where lower is better, e.g. P/E). Loss-making P/E values score 0.
2. A factor score is the mean of its available metric scores.
3. The composite is the weight-normalised mean of the available factor scores;
   ``coverage`` reports how much of the total weight had data behind it.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np
import pandas as pd

import config

log = logging.getLogger(__name__)

# metric -> (factor, higher_is_better, display label)
METRICS: dict[str, tuple[str, bool, str]] = {
    "pe_ttm":           ("Valuation", False, "P/E (TTM)"),
    "pb":               ("Valuation", False, "P/B"),
    "peg":              ("Valuation", False, "PEG"),
    "range_position":   ("Valuation", False, "52W range position"),
    "net_margin":       ("Profitability", True, "Net margin %"),
    "gross_margin":     ("Profitability", True, "Gross margin %"),
    "roe":              ("Profitability", True, "ROE %"),
    "eps_growth":       ("Growth", True, "EPS growth %"),
    "sales_growth":     ("Growth", True, "Sales growth %"),
    "debt_to_equity":   ("Financial Health", False, "Debt/Equity"),
    "margin_volatility": ("Financial Health", False, "Net-margin volatility"),
    "profitable_ratio": ("Financial Health", True, "Profitable-year ratio"),
    "dividend_yield":   ("Dividend", True, "Dividend yield %"),
    "dividend_years":   ("Dividend", True, "Years with dividend"),
}
FACTOR_HELP = {
    "Valuation": "How cheap the stock is versus its peers. Uses P/E (TTM), P/B, PEG and where the "
                 "price sits in its 52-week range. Lower values score higher; loss-makers score 0.",
    "Profitability": "How much profit the business keeps. Uses net margin, gross margin and "
                     "return on equity (ROE). Higher is better.",
    "Growth": "Momentum in the business: latest-year EPS growth and sales growth. Higher is better.",
    "Financial Health": "Balance-sheet and earnings resilience: Debt/Equity (lower is better), "
                        "volatility of net margin across years (lower is better) and the share of "
                        "years the company was profitable.",
    "Dividend": "Cash returned to shareholders: trailing-12-month dividend yield and the number of "
                "fiscal years with a cash dividend. Higher is better.",
}
MOS_HELP = ("Discount required below estimated fair value before a stock counts as being in its "
            "entry zone. 10% means: only buy at or below 90% of fair value. Higher is more cautious.")

# Metrics where a value <= 0 is economically meaningless and should score worst.
POSITIVE_ONLY = {"pe_ttm", "pb", "peg"}


# --- Period helpers ----------------------------------------------------------
def complete_quarters(fin: pd.DataFrame) -> pd.DataFrame:
    """Add derived Q4 rows (FY total − Q1..Q3) where PSX only publishes the annual figure."""
    if fin.empty:
        return fin
    q = fin[fin.period_type == "quarterly"].copy()
    a = fin[fin.period_type == "annual"]
    extra = []
    for _, ann in a.iterrows():
        have = q[(q.symbol == ann.symbol) & (q.fiscal_year == ann.fiscal_year)]
        if set(have.quarter) == {1, 2, 3}:
            row = {"symbol": ann.symbol, "period_type": "quarterly", "fiscal_year": ann.fiscal_year,
                   "quarter": 4, "period_label": f"Q4 FY{ann.fiscal_year}", "derived": 1}
            for col in ("sales", "profit_after_tax", "eps"):
                row[col] = ann[col] - have[col].sum() if pd.notna(ann[col]) else np.nan
            extra.append(row)
    if extra:
        q = pd.concat([q, pd.DataFrame(extra)], ignore_index=True)
    return q.sort_values(["symbol", "fiscal_year", "quarter"]).reset_index(drop=True)


def available_periods(fin: pd.DataFrame) -> list[str]:
    """Period labels newest first: annual 'FY2026' and quarterly 'Q1 FY2027'."""
    if fin.empty:
        return []
    allp = pd.concat([fin[fin.period_type == "annual"], complete_quarters(fin)])
    allp = allp.drop_duplicates("period_label").sort_values(["fiscal_year", "quarter"], ascending=False)
    return allp["period_label"].tolist()


def parse_period(label: str) -> tuple[int, int]:
    """'FY2026' -> (2026, 0); 'Q1 FY2027' -> (2027, 1)."""
    label = label.upper().strip()
    if label.startswith("Q"):
        q, fy = label.split()
        return int(fy.replace("FY", "")), int(q[1])
    return int(label.replace("FY", "")), 0


def period_table(fin: pd.DataFrame, label: str) -> pd.DataFrame:
    """Sales/PAT/EPS/net margin for one period across symbols."""
    fy, q = parse_period(label)
    src = complete_quarters(fin) if q else fin[fin.period_type == "annual"]
    out = src[(src.fiscal_year == fy) & (src.quarter == q)][
        ["symbol", "period_label", "sales", "profit_after_tax", "eps"]].copy()
    out["net_margin"] = out.profit_after_tax / out.sales.replace(0, np.nan) * 100
    return out.reset_index(drop=True)


# --- KPI construction ------------------------------------------------------------
def dividend_summary(div: pd.DataFrame, manual: pd.DataFrame | None = None,
                     today: date | None = None) -> pd.DataFrame:
    """Per-symbol dividend KPIs from scraped PSX announcements plus manual overrides.

    Columns: dps_ttm (cash DPS announced in the last 365 days), dps_last_fy, dividend_years,
    bonus_pct_ttm, last_dividend, last_dividend_date, next_book_closure, dividend_source,
    face_value_assumed.
    """
    today = pd.Timestamp(today or date.today())
    by_fy: dict[tuple[str, int], float] = {}
    out: dict[str, dict] = {}
    if div is not None and not div.empty:
        cash = div[div.kind == "D"]
        for (sym, fy), g in cash.dropna(subset=["fiscal_year"]).groupby(["symbol", "fiscal_year"]):
            by_fy[(sym, int(fy))] = g.dps.sum()
        for sym, g in div.groupby("symbol"):
            c = g[g.kind == "D"]
            recent = c[c.announce_date >= today - pd.Timedelta(days=365)]
            last = c.sort_values("announce_date").iloc[-1] if not c.empty else None
            upcoming = g[g.book_closure_from >= today].sort_values("book_closure_from")
            out[sym] = {
                "dps_ttm": recent.dps.sum() if not recent.empty else np.nan,
                "bonus_pct_ttm": g[(g.kind == "B") & (g.announce_date >= today - pd.Timedelta(days=365))]
                .percent.sum() or np.nan,
                "last_dividend": (f"{last.raw} = Rs {last.dps:,.2f}" if last is not None else None),
                "last_dividend_date": last.announce_date if last is not None else pd.NaT,
                "next_book_closure": upcoming.iloc[0].book_closure_from if not upcoming.empty else pd.NaT,
                "next_book_closure_to": upcoming.iloc[0].book_closure_to if not upcoming.empty else pd.NaT,
                "next_dps": upcoming.iloc[0].dps if not upcoming.empty else np.nan,
                "dividend_source": "PSX",
                "face_value_assumed": bool((~g.face_value_known).any()),
            }
    if manual is not None and not manual.empty:  # manual entries override a whole fiscal year
        for rec in manual.dropna(subset=["dps"]).itertuples():
            by_fy[(rec.symbol, int(rec.fiscal_year))] = rec.dps
            out.setdefault(rec.symbol, {"dividend_source": "manual"})
    for sym, d in out.items():
        fys = {fy: v for (s, fy), v in by_fy.items() if s == sym}
        d["dividend_years"] = sum(1 for v in fys.values() if v and v > 0)
        if fys:
            last_fy = max(fys)
            d["dps_last_fy"], d["dps_fy"] = fys[last_fy], last_fy
            if pd.isna(d.get("dps_ttm", np.nan)):  # manual-only: use latest FY as the run-rate
                d["dps_ttm"] = fys[last_fy]
    return pd.DataFrame.from_dict(out, orient="index").rename_axis("symbol").reset_index() \
        if out else pd.DataFrame(columns=["symbol"])


def dividends_by_fy(div: pd.DataFrame) -> pd.DataFrame:
    """Cash DPS per symbol, fiscal year and type (Final / Interim) for charting."""
    if div is None or div.empty:
        return pd.DataFrame(columns=["symbol", "fiscal_year", "type", "dps"])
    c = div[(div.kind == "D") & div.fiscal_year.notna()].copy()
    c["type"] = np.where(c.tag.eq("F"), "Final", "Interim")
    return (c.groupby(["symbol", "fiscal_year", "type"], as_index=False).dps.sum()
            .assign(fiscal_year=lambda d: d.fiscal_year.astype(int)))


def build_metrics(companies: pd.DataFrame, fin: pd.DataFrame, ratios: pd.DataFrame,
                  prices: pd.DataFrame, manual: pd.DataFrame,
                  fiscal_year: int | None = None,
                  dividends: pd.DataFrame | None = None,
                  balance_sheets: pd.DataFrame | None = None) -> pd.DataFrame:
    """One row per symbol with every KPI used for scoring and display.

    ``fiscal_year`` pins the annual figures (margins, growth, equity) to a
    specific FY; ``None`` uses each company's latest available year. Dividend
    KPIs always use the trailing twelve months of declarations.
    """
    rows = []
    quarters = complete_quarters(fin)
    divsum = dividend_summary(dividends, manual).set_index("symbol")
    bs_latest = (balance_sheets.set_index("symbol")
                 if balance_sheets is not None and not balance_sheets.empty else pd.DataFrame())
    for sym in companies.symbol:
        r: dict = {"symbol": sym}
        name = companies.loc[companies.symbol == sym, "name"]
        r["name"] = name.iloc[0] if len(name) and pd.notna(name.iloc[0]) else sym

        # Market data (latest snapshot)
        px = prices[prices.symbol == sym].sort_values("date")
        if not px.empty:
            last = px.iloc[-1]
            r.update(price=last.close, price_date=last.date.date(), pe_page=last.pe_ttm,
                     volume=last.volume,
                     avg_traded_value=float((px.close * px.volume).tail(20).mean()),
                     market_cap=last.market_cap, shares=last.shares,
                     week52_low=last.week52_low, week52_high=last.week52_high,
                     ytd_change_pct=last.ytd_change_pct)
            if pd.notna(last.week52_low) and pd.notna(last.week52_high) and last.week52_high > last.week52_low:
                r["range_position"] = (last.close - last.week52_low) / (last.week52_high - last.week52_low) * 100

        # Annual figures
        ann = fin[(fin.symbol == sym) & (fin.period_type == "annual")].sort_values("fiscal_year")
        if fiscal_year is not None:
            ann = ann[ann.fiscal_year <= fiscal_year]
        if not ann.empty:
            cur = ann.iloc[-1]
            r.update(fy=int(cur.fiscal_year), sales=cur.sales, pat=cur.profit_after_tax, eps_fy=cur.eps)
            if len(ann) > 1:
                prev = ann.iloc[-2]
                if pd.notna(prev.sales) and prev.sales:
                    r["sales_growth"] = (cur.sales / prev.sales - 1) * 100
            nm = (ann.profit_after_tax / ann.sales.replace(0, np.nan) * 100).dropna()
            if len(nm) >= 2:
                r["margin_volatility"] = nm.std()
            r["profitable_ratio"] = float((ann.profit_after_tax > 0).mean() * 100)

        # TTM EPS from the last four discrete quarters (falls back to price / page P/E)
        qq = quarters[quarters.symbol == sym].tail(4) if not quarters.empty else pd.DataFrame()
        if len(qq) == 4 and qq.eps.notna().all():
            r["eps_ttm"] = qq.eps.sum()
        elif pd.notna(r.get("pe_page")) and r.get("pe_page") and pd.notna(r.get("price")):
            r["eps_ttm"] = r["price"] / r["pe_page"]
        if pd.notna(r.get("price")) and r.get("eps_ttm"):
            r["pe_ttm"] = r["price"] / r["eps_ttm"]
        elif pd.notna(r.get("pe_page")):
            r["pe_ttm"] = r["pe_page"]

        # PSX-published ratios
        rat = ratios[ratios.symbol == sym].sort_values("fiscal_year")
        if r.get("fy") is not None:
            rat = rat[rat.fiscal_year <= r["fy"]]
        if not rat.empty:
            lr = rat.iloc[-1]
            r.update(gross_margin=lr.gross_margin, net_margin=lr.net_margin,
                     eps_growth=lr.eps_growth, peg=lr.peg)
        if pd.isna(r.get("net_margin", np.nan)) and r.get("sales"):
            r["net_margin"] = r["pat"] / r["sales"] * 100

        # Manual balance-sheet & dividend inputs
        # Balance sheet: manual entry for the FY wins; otherwise the latest figures parsed
        # from the company's report PDF.
        man = manual[manual.symbol == sym].sort_values("fiscal_year")
        if r.get("fy") is not None:
            man = man[man.fiscal_year <= r["fy"]]
        equity = debt = None
        eq_rows = man.dropna(subset=["total_equity"]) if not man.empty else man
        if not eq_rows.empty:
            eq = eq_rows.iloc[-1]
            equity, debt = eq.total_equity, eq.total_debt
            r["balance_source"] = f"Manual (FY{int(eq.fiscal_year)})"
        elif balance_sheets is not None and sym in bs_latest.index:
            b = bs_latest.loc[sym]
            equity, debt, r["cash"] = b.total_equity, b.total_debt, b.cash
            r["balance_source"] = (f"Report {pd.Timestamp(b.period_end):%b %Y}"
                                   if pd.notna(b.period_end) else "Report")
            # Unit sanity check: a P/B below 0.02 or above 200 means the report's units were
            # misread (plain rupees or millions instead of thousands) – rescale and flag it.
            if equity and pd.notna(equity) and r.get("price") and r.get("shares"):
                implied_pb = r["price"] / (equity * 1000 / r["shares"])
                for bad, factor, unit in ((implied_pb < 0.02, 0.001, "rupees"),
                                          (implied_pb > 200, 1000.0, "millions")):
                    if bad:
                        equity *= factor
                        debt = debt * factor if debt is not None and pd.notna(debt) else debt
                        r["cash"] = r["cash"] * factor if pd.notna(r.get("cash")) else r.get("cash")
                        r["balance_source"] += f" (units corrected: report in {unit})"
        if equity and pd.notna(equity) and equity > 0:
            r["total_equity"] = equity
            if r.get("shares"):
                r["bvps"] = equity * 1000 / r["shares"]
                if r.get("price"):
                    r["pb"] = r["price"] / r["bvps"]
            if pd.notna(r.get("pat")):
                r["roe"] = r["pat"] / equity * 100
            if debt is not None and pd.notna(debt):
                r["debt_to_equity"] = debt / equity

        # Dividends: PSX announcements (TTM) with manual per-FY overrides
        if sym in divsum.index:
            d = divsum.loc[sym].to_dict()
            r.update({k: v for k, v in d.items() if k != "symbol"})
            r["dps"] = d.get("dps_ttm")
            r["dividend_years"] = d.get("dividend_years")
            if pd.notna(r["dps"]) and r.get("price"):
                r["dividend_yield"] = r["dps"] / r["price"] * 100
            if pd.notna(r["dps"]) and r.get("eps_ttm") and r["eps_ttm"] > 0:
                r["payout_ratio"] = r["dps"] / r["eps_ttm"] * 100
        elif dividends is not None:  # announcements loaded but none declared -> genuine zero
            r["dps"], r["dividend_yield"], r["dividend_years"] = 0.0, 0.0, 0
        rows.append(r)

    df = pd.DataFrame(rows)
    for col in list(METRICS) + ["price", "eps_ttm", "bvps", "dps", "payout_ratio", "market_cap",
                                "last_dividend", "last_dividend_date", "next_book_closure", "next_book_closure_to",
                                "next_dps", "dividend_source", "bonus_pct_ttm", "balance_source",
                                "total_equity", "cash"]:
        if col not in df:
            df[col] = np.nan
    return df


# --- Scoring -----------------------------------------------------------------------
def _metric_score(s: pd.Series, higher_better: bool, positive_only: bool) -> pd.Series:
    s = pd.to_numeric(s, errors="coerce")
    bad = s <= 0 if positive_only else pd.Series(False, index=s.index)
    valid = s.where(~bad)
    if valid.notna().sum() == 0:
        return pd.Series(np.where(bad, 0.0, np.nan), index=s.index)
    if valid.notna().sum() == 1:
        score = valid.where(valid.isna(), 50.0)
    else:
        score = valid.rank(pct=True, ascending=higher_better)
        lo, hi = score.min(), score.max()
        score = (score - lo) / (hi - lo) * 100 if hi > lo else score * 0 + 50
    return score.where(~bad, 0.0)


def score_peers(metrics: pd.DataFrame, weights: dict[str, float] | None = None) -> pd.DataFrame:
    """Add per-metric scores, factor scores, composite score and rank."""
    weights = weights or config.DEFAULT_WEIGHTS
    df = metrics.copy()
    for m, (_, hib, _) in METRICS.items():
        df[f"s_{m}"] = _metric_score(df[m], hib, m in POSITIVE_ONLY)

    factors = sorted({f for f, _, _ in METRICS.values()}, key=list(config.DEFAULT_WEIGHTS).index)
    for f in factors:
        cols = [f"s_{m}" for m, (fac, _, _) in METRICS.items() if fac == f]
        df[f] = df[cols].mean(axis=1, skipna=True)

    w = pd.Series({f: max(weights.get(f, 0.0), 0.0) for f in factors})
    fac = df[factors]
    mask = fac.notna()
    wsum = mask.mul(w, axis=1).sum(axis=1)
    df["composite"] = (fac.fillna(0).mul(w, axis=1).sum(axis=1) / wsum.replace(0, np.nan)).round(1)
    df["coverage"] = (wsum / w.sum() * 100).round(0) if w.sum() else 0
    df["rank"] = df["composite"].rank(ascending=False, method="min").astype("Int64")
    return df.sort_values("composite", ascending=False).reset_index(drop=True)


# --- Valuation & recommendation --------------------------------------------------------
ENTRY_STATUS_TEXT = {
    "in_zone": "In entry zone",
    "near": "Near entry zone",
    "wait": "Above entry zone",
    "na": "No entry estimate",
}


@dataclass
class Recommendation:
    symbol: str
    action: str           # Buy / Hold / Watch
    composite: float
    fair_value: float | None
    upside_pct: float | None
    entry_price: float | None
    entry_window: str
    horizon: str
    next_catalyst: str
    rationale: str
    name: str = ""
    price: float | None = None
    entry_status: str = "na"               # in_zone / near / wait / na
    distance_to_entry_pct: float | None = None   # +x% = price is x% above entry
    horizon_months: tuple[int, int] | None = None
    next_results_date: date | None = None
    next_results_text: str = ""
    dividend_note: str = ""
    book_closure_date: date | None = None
    strengths: list[str] = field(default_factory=list)
    weaknesses: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    dividend_yield: float | None = None
    pe_ttm: float | None = None


def _next_results(today: date, last_result: date | None) -> tuple[date | None, str]:
    """Estimated next results date (+ explanation). PSX companies report roughly quarterly."""
    if last_result:
        est = last_result + timedelta(days=91)
        while est < today:
            est += timedelta(days=91)
        return est, f"≈ {est:%d %b %Y} (about 3 months after the last results on {last_result:%d %b %Y})"
    upcoming = sorted(config.RESULT_WINDOWS.items(), key=lambda kv: (kv[1][0] - today.month) % 12)
    name, (month, when) = upcoming[0]
    year = today.year + (1 if month < today.month else 0)
    return date(year, month, 25), f"{name} usually in {when}"


def _num(v) -> float | None:
    return float(v) if v is not None and pd.notna(v) else None


def recommend(scored: pd.DataFrame, announcements: pd.DataFrame | None = None,
              margin_of_safety: float = config.MARGIN_OF_SAFETY,
              today: date | None = None) -> list[Recommendation]:
    """Rule-based Buy/Hold/Watch with peer-multiple fair value and entry zones."""
    today = today or date.today()
    pes = scored.pe_ttm[(scored.pe_ttm > 0)]
    pbs = scored.pb[(scored.pb > 0)]
    peer_pe = pes.median() if len(pes) else np.nan
    peer_pb = pbs.median() if len(pbs) else np.nan
    factors = list(config.DEFAULT_WEIGHTS)
    recs = []

    for _, r in scored.iterrows():
        estimates = []
        if pd.notna(peer_pe) and pd.notna(r.eps_ttm) and r.eps_ttm > 0:
            estimates.append(peer_pe * r.eps_ttm)
        if pd.notna(peer_pb) and pd.notna(r.bvps) and r.bvps > 0:
            estimates.append(peer_pb * r.bvps)
        fair = float(np.mean(estimates)) if estimates else None
        price = _num(r.price)
        upside = (fair / price - 1) * 100 if fair and price else None
        entry = fair * (1 - margin_of_safety) if fair else None
        comp = float(r.composite) if pd.notna(r.composite) else 0.0

        loss_making = pd.notna(r.eps_ttm) and r.eps_ttm <= 0
        if not loss_making and comp >= 60 and upside is not None and upside >= 10:
            action = "Buy"
        elif not loss_making and (comp >= 45 or (upside is not None and upside > -10)):
            action = "Hold"
        else:
            action = "Watch"

        dist = (price / entry - 1) * 100 if entry and price else None
        if entry is None or price is None:
            status, window = "na", "Not enough data to estimate an entry price"
        elif price <= entry:
            status, window = "in_zone", f"Price is at or below the entry price of Rs {entry:,.2f}"
        elif price <= entry * 1.10:
            status, window = "near", (f"Price is {dist:.1f}% above entry – accumulate on dips "
                                      f"toward Rs {entry:,.2f}")
        else:
            status, window = "wait", (f"Price is {dist:.1f}% above entry – wait for a pullback to "
                                      f"Rs {entry:,.2f} or an earnings upgrade")

        h_months = {"Buy": (6, 12), "Hold": (12, 24), "Watch": None}[action]
        horizon = {"Buy": "6–12 months – re-rating toward the peer multiple",
                   "Hold": "12–24 months – earn carry and dividends",
                   "Watch": "Re-assess after the next results"}[action]

        last_res = None
        if announcements is not None and not announcements.empty:
            a = announcements[(announcements.symbol == r.symbol)
                              & announcements.title.str.contains("Financial Results", case=False, na=False)]
            if not a.empty and pd.notna(a.date.max()):
                last_res = pd.to_datetime(a.date.max()).date()
        nr_date, nr_text = _next_results(today, last_res)

        nbc = r.get("next_book_closure")
        bc_date = pd.Timestamp(nbc).date() if pd.notna(nbc) else None
        if bc_date:
            amt = f" (Rs {r.next_dps:,.2f}/share)" if pd.notna(r.get("next_dps")) else ""
            div_note = (f"Book closure from {bc_date:%d %b %Y}{amt}. Buy at least 2 trading days "
                        "before to be entitled.")
        elif isinstance(r.get("last_dividend"), str):
            div_note = f"Last declared {r.last_dividend}"
            if pd.notna(r.get("last_dividend_date")):
                div_note += f" in {pd.Timestamp(r.last_dividend_date):%b %Y}"
        elif pd.notna(r.get("dividend_years")) and r.dividend_years == 0:
            div_note = "No cash dividend declared in the last 12 months"
        else:
            div_note = "No dividend data"
        if pd.notna(r.get("dividend_yield")) and r.dividend_yield > 0:
            div_note = f"Yield {r.dividend_yield:.1f}% (TTM). " + div_note

        fs = {f: r[f] for f in factors if pd.notna(r.get(f))}
        strong = [f for f, v in sorted(fs.items(), key=lambda kv: -kv[1]) if v >= 60][:3]
        weak = [f for f, v in sorted(fs.items(), key=lambda kv: kv[1]) if v < 40][:3]
        warns = []
        if loss_making:
            warns.append("Loss-making on a TTM basis")
        if r.coverage < 60:
            warns.append(f"Only {r.coverage:.0f}% of factor weight has data")

        bits = []
        if strong:
            bits.append("strong " + " & ".join(strong).lower())
        if weak:
            bits.append("weak " + " & ".join(weak).lower())
        if upside is not None:
            bits.append(f"{upside:+.0f}% vs peer-multiple fair value")
        bits += [w.lower() for w in warns]

        recs.append(Recommendation(
            symbol=r.symbol, action=action, composite=comp, fair_value=fair, upside_pct=upside,
            entry_price=entry, entry_window=window, horizon=horizon,
            next_catalyst=f"Next results {nr_text}. {div_note}",
            rationale="; ".join(bits).capitalize() or "Limited data",
            name=str(r.get("name") or r.symbol), price=price, entry_status=status,
            distance_to_entry_pct=dist, horizon_months=h_months, next_results_date=nr_date,
            next_results_text=nr_text, dividend_note=div_note, book_closure_date=bc_date,
            strengths=strong, weaknesses=weak, warnings=warns,
            dividend_yield=_num(r.get("dividend_yield")), pe_ttm=_num(r.get("pe_ttm"))))
    return recs


def recommendations_frame(recs: list[Recommendation]) -> pd.DataFrame:
    return pd.DataFrame([r.__dict__ for r in recs])
