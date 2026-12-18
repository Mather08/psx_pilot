"""The only place the bot talks to the embedded PSX Analyzer engine.

The engine's modules use flat imports (`import config`), so the engine folder goes on
sys.path, and PSX_DATA_DIR is set before `config` is first imported so the engine's
database lives in psx_trader/data.
"""
from __future__ import annotations

import logging
import math
import os
import sys
from datetime import date, timedelta
from types import SimpleNamespace

from . import ENGINE_DIR
from .models import Signal
from .settings import Settings

log = logging.getLogger(__name__)
_engine: SimpleNamespace | None = None


def engine(settings: Settings) -> SimpleNamespace:
    """Import the engine once, pointed at the bot's data folder."""
    global _engine
    if _engine is None:
        os.environ["PSX_DATA_DIR"] = str(settings.data_dir)
        if str(ENGINE_DIR) not in sys.path:
            sys.path.insert(0, str(ENGINE_DIR))
        import config, database, etl, forecast, freshness, planner, portfolio_core, scraper  # noqa: E401
        database.init_db()
        _engine = SimpleNamespace(config=config, db=database, etl=etl, forecast=forecast,
                                  freshness=freshness, planner=planner, pc=portfolio_core,
                                  scraper=scraper, client=None)
    return _engine


def universe(settings: Settings) -> dict[str, list[str]]:
    """Sector -> symbols to score. Problem companies and non-ordinary shares are skipped."""
    e = engine(settings)
    companies = e.db.get_companies()
    groups = e.pc.industry_map(companies)
    if "ALL" in settings.sectors:        # every PSX sector (virtual groups like STEEL stay inside theirs)
        sectors = [g for g in groups if g not in e.config.INDUSTRY_GROUPS]
    else:
        sectors = list(settings.sectors)
        unknown = [s for s in sectors if s not in groups]
        if unknown:
            raise ValueError(f"Unknown sector(s) {unknown}. Known: ALL, {', '.join(groups)}")
    uni = e.pc.universe_symbols({"inds": sectors, "skip_problem": True}, companies, groups)
    excluded = set(settings.exclude_symbols)
    uni = {k: [s for s in v if s not in excluded] for k, v in uni.items()}
    # Always-include symbols are scored with their own sector's peers.
    sector_of = dict(zip(companies.symbol, companies.sector))
    for sym in settings.include_symbols:
        sec = sector_of.get(sym)
        if sec is None:
            raise ValueError(f"INCLUDE_SYMBOLS: {sym} is not a known PSX symbol")
        if not any(sym in v for v in uni.values()):
            uni.setdefault(sec, [s for s in groups.get(sec, []) if s not in excluded])
    return {k: v for k, v in uni.items() if v}


def refresh(settings: Settings, symbols: list[str], reports: bool = False,
            progress=None) -> str:
    """Fetch fresh PSX data for ``symbols`` (report PDFs only when asked: slow OCR)."""
    e = engine(settings)
    progress = progress or (lambda i, n, msg: log.debug("%s/%s %s", i, n, msg))
    result = e.etl.run_etl(sorted(set(symbols)), dividends=True, reports=reports, progress=progress)
    e.pc.clear_cache()
    hist = refresh_history(settings, progress)
    return f"{result.summary}; price history: {hist}"


def refresh_history(settings: Settings, progress=None, days: int = 400) -> str:
    """Download any missing PSX daily Market Summary files (the first time: about 5 minutes)."""
    e = engine(settings)
    st = e.etl.load_price_history(date.today() - timedelta(days=days),
                                  progress=progress or (lambda i, n, msg: None))
    return f"{st['fetched']} new day(s), {st['failed']} failed"


def history(settings: Settings, symbols: list[str] | None = None, days: int = 400):
    """Daily OHLCV rows from the engine's price_history table."""
    import pandas as pd
    from sqlalchemy import select
    e = engine(settings)
    PH = e.db.PriceHistory
    stmt = select(PH.symbol, PH.date, PH.open, PH.high, PH.low, PH.close, PH.volume).where(
        PH.date >= date.today() - timedelta(days=days))
    if symbols is not None:
        stmt = stmt.where(PH.symbol.in_(symbols))
    with e.db.get_engine().connect() as con:
        df = pd.read_sql(stmt.order_by(PH.symbol, PH.date), con)
    if not df.empty:
        df["date"] = pd.to_datetime(df["date"]).dt.date
    return df


def _technicals(settings: Settings, symbols: list[str], snapshots: dict) -> dict:
    """symbol -> Technicals, with today's snapshot appended when it is newer than the history."""
    import pandas as pd
    from . import technicals as ta
    hist = history(settings, symbols, days=200)
    out = {}
    if hist.empty:
        return out
    for sym, g in hist.groupby("symbol"):
        g = g[["date", "open", "close", "volume"]].dropna(subset=["close"])
        snap = snapshots.get(sym)
        if snap and snap[1] and (g.empty or snap[1] > g["date"].iloc[-1]):
            g = pd.concat([g, pd.DataFrame([{"date": snap[1], "open": None, "close": snap[0],
                                              "volume": snap[2] or 0}])], ignore_index=True)
        out[sym] = ta.latest(g)
    return out


def _daily_vol_pct(e, symbols: list[str]) -> dict[str, float]:
    """Latest EWMA daily volatility (%) from stored price history; empty if none stored."""
    hist = e.db.get_history(symbols, start=date.today() - timedelta(days=400))
    out: dict[str, float] = {}
    if hist.empty:
        return out
    import numpy as np
    for sym, g in hist.groupby("symbol"):
        closes = g.sort_values("date").close.dropna()
        closes = closes[closes > 0]
        if len(closes) < 30:
            continue
        vol = e.forecast.ewma_vol(np.diff(np.log(closes.to_numpy())))
        if len(vol) and math.isfinite(vol[-1]):
            out[sym] = float(vol[-1]) * 100
    return out


def _f(v) -> float | None:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def signals(settings: Settings, uni: dict[str, list[str]] | None = None) -> list[Signal]:
    """Score every sector against its own peers and return one Signal per stock."""
    e = engine(settings)
    uni = uni if uni is not None else universe(settings)
    weights = tuple(e.planner.OBJECTIVES[settings.engine_objective].items())
    all_syms = [s for v in uni.values() for s in v]
    vols = _daily_vol_pct(e, all_syms)
    out: list[Signal] = []
    scored_by_sector = {}
    for sector, syms in uni.items():
        scored, recs = e.pc.analyse_industry(tuple(sorted(syms)), weights, settings.margin_of_safety)
        if scored.empty:
            log.warning("No stored data for sector %s; run a refresh", sector)
            continue
        scored_by_sector[sector] = (scored, recs)
    snaps = {}
    for scored, _ in scored_by_sector.values():
        for _, row in scored.iterrows():
            pd_ = row.get("price_date")
            snaps[row["symbol"]] = (_f(row.get("price")), pd_ if isinstance(pd_, date) else None, _f(row.get("volume")))
    techs = _technicals(settings, list(snaps), snaps)
    for sector, (scored, recs) in scored_by_sector.items():
        rows = scored.set_index("symbol")
        for r in recs:
            row = rows.loc[r.symbol]
            pd_ = row.get("price_date")
            t = techs.get(r.symbol)
            out.append(Signal(
                symbol=r.symbol, sector=sector, action=r.action, composite=float(r.composite),
                price=_f(r.price), price_date=pd_ if isinstance(pd_, date) else None,
                fair_value=_f(r.fair_value), upside_pct=_f(r.upside_pct), entry_price=_f(r.entry_price),
                entry_status=r.entry_status, distance_to_entry_pct=_f(r.distance_to_entry_pct),
                traded_value=_f(row.get("avg_traded_value")) or (t.avg_traded_value if t else None),
                daily_vol_pct=vols.get(r.symbol) or (t.daily_vol_pct if t else None),
                name=r.name, tech=t))
    return out


def live_quotes(settings: Settings, symbols: list[str]) -> dict:
    """symbol -> Quote from each company page on the PSX Data Portal (about 1 second per symbol).

    The portal's delay versus the exchange is not documented; for live day trading, reading prices
    from the broker's own app is the better source once that app is known.
    """
    import re
    from datetime import datetime

    from bs4 import BeautifulSoup

    from .models import Quote
    e = engine(settings)
    e.client = e.client or e.scraper.PSXClient()
    out = {}
    for sym in symbols:
        try:
            html = e.client.get_html(e.config.COMPANY_URL.format(symbol=sym))
            soup = BeautifulSoup(html, "lxml")
            q = e.scraper.parse_quote(soup)
        except Exception as exc:
            log.warning("Quote for %s failed: %s", sym, exc)
            continue
        if not q.get("close"):
            continue
        as_of = None
        details = soup.select_one(".quote__details")
        m = re.search(r"As of \w+,\s*([A-Za-z]{3} \d{1,2}, \d{4} \d{1,2}:\d{2} [AP]M)",
                      details.get_text(" ", strip=True) if details else "")
        if m:
            try:
                as_of = datetime.strptime(m.group(1), "%b %d, %Y %I:%M %p")
            except ValueError:
                pass
        out[sym] = Quote(sym, q["close"], q.get("open"), q.get("high"), q.get("low"), q.get("ldcp"),
                         q.get("volume"), as_of)
    return out


def latest_prices(settings: Settings, symbols: list[str]) -> dict[str, tuple[float, date]]:
    """symbol -> (latest close, its date) from the engine's price snapshots."""
    e = engine(settings)
    px = e.db.latest_prices(symbols)
    if px.empty:
        return {}
    return {s: (float(r.close), r.date.date()) for s, r in px.iterrows() if _f(r.close)}


def is_stale(settings: Settings, price_date: date | None, today: date) -> bool:
    return engine(settings).freshness.is_stale(price_date, today)
