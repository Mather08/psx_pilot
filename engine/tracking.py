"""Portfolio tracking: holdings and P&L from recorded trades, dividends received, plan progress
and alerts. Pure functions over DataFrames (no web or UI code), so they are easy to test.

Conventions
-----------
* Average-cost method: buys raise the average cost (fees included); sells realise
  (sell price − average cost) × shares − sell fees and leave the average cost unchanged.
* Dividend entitlement: shares held at the close ``ENTITLEMENT_LAG`` trading days before the
  first book-closure day (PSX settles T+2). Amounts are estimates – the gross figure is
  shares × DPS; the net figure deducts withholding tax at ``DIVIDEND_WHT``.
"""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
from pandas.tseries.offsets import BDay

ENTITLEMENT_LAG = 2          # trading days before book closure the shares must be held
DIVIDEND_WHT = 0.15          # withholding tax for filers on listed-company dividends
ALERT_BOOK_CLOSURE_DAYS = 14
ALERT_RESULTS_DAYS = 7
ALERT_INSTALMENT_DAYS = 3


def _today(today: date | None) -> pd.Timestamp:
    return pd.Timestamp(today or date.today()).normalize()


def positions(tx: pd.DataFrame, as_of: pd.Timestamp | None = None) -> pd.DataFrame:
    """Replay trades (in date order) into per-symbol shares, average cost and realised P&L."""
    cols = ["symbol", "shares", "avg_cost", "cost_basis", "realized", "invested", "first_buy", "last_trade", "trades"]
    if tx is None or tx.empty:
        return pd.DataFrame(columns=cols)
    t = tx if as_of is None else tx[tx.trade_date <= as_of]
    rows = []
    for sym, g in t.sort_values(["trade_date", "id"] if "id" in t else ["trade_date"]).groupby("symbol"):
        shares = cost = realized = invested = 0.0
        for r in g.itertuples():
            fees = float(r.fees or 0)
            if r.side == "BUY":
                shares += r.shares
                cost += r.shares * r.price + fees
                invested += r.shares * r.price + fees
            else:
                qty = min(r.shares, shares)
                avg = cost / shares if shares else 0.0
                realized += qty * (r.price - avg) - fees
                cost -= qty * avg
                shares -= qty
        buys = g[g.side == "BUY"]
        rows.append({"symbol": sym, "shares": shares, "avg_cost": cost / shares if shares > 1e-9 else np.nan,
                     "cost_basis": cost if shares > 1e-9 else 0.0, "realized": realized, "invested": invested,
                     "first_buy": buys.trade_date.min() if not buys.empty else pd.NaT,
                     "last_trade": g.trade_date.max(), "trades": len(g)})
    return pd.DataFrame(rows, columns=cols)


def shares_held_on(tx: pd.DataFrame, symbol: str, cutoff: pd.Timestamp) -> float:
    g = tx[(tx.symbol == symbol) & (tx.trade_date <= cutoff)]
    return float(g.loc[g.side == "BUY", "shares"].sum() - g.loc[g.side == "SELL", "shares"].sum())


def dividend_entitlements(tx: pd.DataFrame, div: pd.DataFrame, today: date | None = None) -> pd.DataFrame:
    """Cash dividends the recorded trades entitle you to: received (closure passed) and expected."""
    cols = ["symbol", "announce_date", "book_closure_from", "cutoff", "dps", "raw", "shares", "gross", "net", "status"]
    if tx is None or tx.empty or div is None or div.empty:
        return pd.DataFrame(columns=cols)
    now = _today(today)
    cash = div[(div.kind == "D") & div.book_closure_from.notna() & div.symbol.isin(tx.symbol.unique())]
    rows = []
    for r in cash.itertuples():
        bc = pd.Timestamp(r.book_closure_from)
        cutoff = (bc - BDay(ENTITLEMENT_LAG)).normalize()
        held_now = shares_held_on(tx, r.symbol, now)
        shares = shares_held_on(tx, r.symbol, cutoff) if cutoff <= now else held_now
        if shares <= 0:
            continue
        gross = shares * float(r.dps or 0)
        rows.append({"symbol": r.symbol, "announce_date": r.announce_date, "book_closure_from": bc, "cutoff": cutoff,
                     "dps": r.dps, "raw": r.raw, "shares": shares, "gross": gross, "net": gross * (1 - DIVIDEND_WHT),
                     "status": "received" if bc <= now else "expected"})
    return pd.DataFrame(rows, columns=cols).sort_values("book_closure_from", ascending=False) \
        if rows else pd.DataFrame(columns=cols)


def holdings(tx: pd.DataFrame, prices: pd.DataFrame, div: pd.DataFrame, companies: pd.DataFrame | None = None,
             today: date | None = None) -> tuple[pd.DataFrame, dict, pd.DataFrame]:
    """Holdings table, portfolio totals and dividend entitlements.

    ``prices`` is indexed by symbol with ``close`` and ``date`` (latest snapshot).
    """
    pos = positions(tx)
    ents = dividend_entitlements(tx, div, today)
    received = ents[ents.status == "received"].groupby("symbol").net.sum() if not ents.empty else pd.Series(dtype=float)
    expected = ents[ents.status == "expected"].groupby("symbol").net.sum() if not ents.empty else pd.Series(dtype=float)
    if pos.empty:
        totals = {k: 0.0 for k in ("market_value", "cost_basis", "unrealized", "realized", "dividends",
                                   "expected_dividends", "total_return", "invested")}
        totals.update(total_return_pct=None, positions=0)
        return pos, totals, ents
    h = pos.copy()
    h["price"] = h.symbol.map(prices["close"]) if not prices.empty else np.nan
    h["price_date"] = h.symbol.map(prices["date"]) if not prices.empty else pd.NaT
    h["market_value"] = h.shares * h.price
    h["unrealized"] = h.market_value - h.cost_basis
    h["unrealized_pct"] = np.where(h.cost_basis > 0, h.unrealized / h.cost_basis * 100, np.nan)
    h["dividends"] = h.symbol.map(received).fillna(0.0)
    h["expected_dividends"] = h.symbol.map(expected).fillna(0.0)
    h["total_return"] = h.unrealized.fillna(0) + h.realized + h.dividends
    mv = h.market_value.sum(skipna=True)
    h["weight"] = np.where(h.shares > 1e-9, h.market_value / mv if mv else np.nan, 0.0)
    if companies is not None and not companies.empty:
        meta = companies.set_index("symbol")
        h["name"] = h.symbol.map(meta["name"])
        h["sector"] = h.symbol.map(meta["sector"])
    open_ = h[h.shares > 1e-9]
    totals = {
        "positions": int(len(open_)), "market_value": float(open_.market_value.sum(skipna=True)),
        "cost_basis": float(open_.cost_basis.sum()), "unrealized": float(open_.unrealized.sum(skipna=True)),
        "realized": float(h.realized.sum()), "dividends": float(h.dividends.sum()),
        "expected_dividends": float(h.expected_dividends.sum()), "invested": float(h.invested.sum()),
    }
    totals["total_return"] = totals["unrealized"] + totals["realized"] + totals["dividends"]
    totals["total_return_pct"] = totals["total_return"] / totals["invested"] * 100 if totals["invested"] else None
    totals["unrealized_pct"] = totals["unrealized"] / totals["cost_basis"] * 100 if totals["cost_basis"] else None
    return h.sort_values(["shares", "market_value"], ascending=[False, False]).reset_index(drop=True), totals, ents


def tranche_ref(d, symbol: str) -> str:
    return f"{pd.Timestamp(d):%Y-%m-%d}|{symbol}"


def plan_progress(snapshot: dict, tx: pd.DataFrame, prices: pd.DataFrame,
                  today: date | None = None) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Planned vs actual per stock and the status of every planned instalment."""
    now = _today(today)
    alloc = pd.DataFrame(snapshot.get("allocations", []))
    tranches = pd.DataFrame(snapshot.get("tranches", []))
    tx = tx if tx is not None else pd.DataFrame()
    buys = tx[tx.side == "BUY"] if not tx.empty else tx
    done_refs = set(buys.tranche_ref.dropna()) if not buys.empty else set()

    by_sym = []
    for r in alloc.itertuples() if not alloc.empty else []:
        b = buys[buys.symbol == r.symbol] if not buys.empty else buys
        spent = float((b.shares * b.price + b.fees.fillna(0)).sum()) if not b.empty else 0.0
        bought = float(b.shares.sum()) if not b.empty else 0.0
        by_sym.append({"symbol": r.symbol, "sector": getattr(r, "sector", None), "planned_amount": r.amount,
                       "planned_shares": getattr(r, "est_shares", None), "spent": spent, "bought_shares": bought,
                       "progress": min(spent / r.amount, 1.5) if r.amount else 0.0,
                       "avg_price": spent / bought if bought else np.nan,
                       "price": prices["close"].get(r.symbol, np.nan) if not prices.empty else np.nan})
    status_rows = []
    for t in tranches.itertuples() if not tranches.empty else []:
        ref = tranche_ref(t.date, t.symbol)
        d = pd.Timestamp(t.date)
        price = prices["close"].get(t.symbol, np.nan) if not prices.empty else np.nan
        price_ok = bool(pd.notna(price) and price <= t.limit_price * 1.0001)
        if ref in done_refs:
            st = "done"
        elif d <= now:
            st = "due"
        else:
            st = "upcoming"
        status_rows.append({"ref": ref, "date": d, "symbol": t.symbol, "sector": getattr(t, "sector", None),
                            "amount": t.amount, "limit_price": t.limit_price, "est_shares": t.est_shares,
                            "condition": t.condition, "reason": t.reason, "status": st, "price": price,
                            "price_ok": price_ok})
    prog = pd.DataFrame(by_sym)
    sched = pd.DataFrame(status_rows)
    planned = float(alloc.amount.sum()) if not alloc.empty else 0.0
    spent = float(prog.spent.sum()) if not prog.empty else 0.0
    summary = {"planned": planned, "spent": spent, "progress": spent / planned if planned else 0.0,
               "instalments": len(sched), "done": int((sched.status == "done").sum()) if not sched.empty else 0,
               "due": int((sched.status == "due").sum()) if not sched.empty else 0}
    return prog, sched, summary


def alerts(recs: dict, held: set[str], plan_symbols: set[str], div: pd.DataFrame,
           due_instalments: list[dict], today: date | None = None) -> list[dict]:
    """In-app alerts for held and planned stocks. ``recs`` maps symbol -> Recommendation."""
    now = _today(today)
    out: list[dict] = []
    watch = held | plan_symbols
    for sym in sorted(watch):
        r = recs.get(sym)
        if r is None:
            continue
        if r.entry_status == "in_zone" and r.price and r.entry_price:
            out.append({"kind": "entry_zone", "severity": "success", "symbol": sym,
                        "title": f"{sym} is in its entry zone",
                        "detail": f"Price Rs {r.price:,.2f} ≤ entry Rs {r.entry_price:,.2f} ({r.action})."})
        if r.next_results_date and sym in held:
            days = (pd.Timestamp(r.next_results_date) - now).days
            if 0 <= days <= ALERT_RESULTS_DAYS:
                out.append({"kind": "results", "severity": "info", "symbol": sym,
                            "title": f"{sym} results expected in about {days} day(s)",
                            "detail": f"Estimated {pd.Timestamp(r.next_results_date):%d %b %Y}. Re-check the plan afterwards."})
    if div is not None and not div.empty:
        upcoming = div[(div.kind == "D") & div.book_closure_from.notna() & div.symbol.isin(watch)]
        for d in upcoming.itertuples():
            bc = pd.Timestamp(d.book_closure_from)
            if not (now <= bc <= now + timedelta(days=ALERT_BOOK_CLOSURE_DAYS)):
                continue
            cutoff = (bc - BDay(ENTITLEMENT_LAG)).normalize()
            out.append({"kind": "book_closure", "severity": "warning", "symbol": d.symbol,
                        "title": f"{d.symbol} book closure on {bc:%d %b}",
                        "detail": f"Rs {float(d.dps or 0):,.2f}/share ({d.raw}). Hold shares by {cutoff:%d %b} to be entitled."})
    for t in due_instalments:
        if (t["date"] - now).days > ALERT_INSTALMENT_DAYS:
            continue
        ok = "price is within the limit" if t["price_ok"] else "price is above the limit – wait"
        out.append({"kind": "instalment", "severity": "success" if t["price_ok"] else "info", "symbol": t["symbol"],
                    "title": f"Instalment {'due' if t['date'] <= now else 'coming'}: {t['symbol']} Rs {t['amount']:,.0f}",
                    "detail": f"{t['plan_name']} · limit Rs {t['limit_price']:,.2f} on {t['date']:%d %b} – {ok}.",
                    "plan_id": t["plan_id"], "ref": t["ref"]})
    order = {"instalment": 0, "book_closure": 1, "entry_zone": 2, "results": 3}
    return sorted(out, key=lambda a: (order.get(a["kind"], 9), a["symbol"]))
