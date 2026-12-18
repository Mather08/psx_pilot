"""Persistence layer: SQLAlchemy 2.0 models, session handling, upserts and read helpers.

Works on SQLite (default) and PostgreSQL. Every scraped record is upserted on a
natural unique key, so re-running the ETL updates rows in place while daily price
snapshots accumulate into a history over time.
"""
from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any, Iterable, Iterator

import pandas as pd
from sqlalchemy import (
    Date, DateTime, Float, Index, Integer, String, Text, UniqueConstraint,
    create_engine, delete, event, func, insert, inspect, select, text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

import config

log = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


class Company(Base):
    __tablename__ = "companies"
    symbol: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255))
    sector: Mapped[str | None] = mapped_column(String(128), index=True)
    sector_verified: Mapped[int] = mapped_column(Integer, default=0)  # 1 = scraped from PSX
    in_allshr: Mapped[int] = mapped_column(Integer, default=0)
    shares_m: Mapped[float | None] = mapped_column(Float)
    face_value: Mapped[float | None] = mapped_column(Float)   # PKR; dividends are % of this
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Dividend(Base):
    """Cash dividends / bonus issues declared in PSX financial announcements."""
    __tablename__ = "dividends"
    __table_args__ = (UniqueConstraint("symbol", "announce_date", "raw", "kind", "tag",
                                       name="uq_dividend"),
                      Index("ix_div_symbol_date", "symbol", "announce_date"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(16))
    announce_date: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    period_code: Mapped[str | None] = mapped_column(String(8))     # YR / HYR / IQ / IIIQ
    fiscal_year: Mapped[int | None] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(1))                     # D = cash, B = bonus
    tag: Mapped[str | None] = mapped_column(String(4))               # F = final, i/ii/iii = interim
    percent: Mapped[float | None] = mapped_column(Float)             # % of face value
    amount: Mapped[float | None] = mapped_column(Float)              # PKR/share when stated directly
    raw: Mapped[str] = mapped_column(Text)
    eps_reported: Mapped[float | None] = mapped_column(Float)
    agm_date: Mapped[date | None] = mapped_column(Date)
    book_closure_from: Mapped[date | None] = mapped_column(Date)
    book_closure_to: Mapped[date | None] = mapped_column(Date)


class BalanceSheetRecord(Base):
    """Balance-sheet figures parsed from a report PDF (PKR '000); one row per document."""
    __tablename__ = "balance_sheets"
    __table_args__ = (UniqueConstraint("symbol", "doc_url", name="uq_bs_doc"),
                      Index("ix_bs_symbol", "symbol", "period_end"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(16))
    doc_url: Mapped[str] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    announce_date: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    total_equity: Mapped[float | None] = mapped_column(Float)
    total_liabilities: Mapped[float | None] = mapped_column(Float)
    total_assets: Mapped[float | None] = mapped_column(Float)
    total_debt: Mapped[float | None] = mapped_column(Float)
    cash: Mapped[float | None] = mapped_column(Float)
    scope: Mapped[str | None] = mapped_column(String(16))
    page: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))   # parsed / check / scanned / no_balance_sheet / error
    note: Mapped[str | None] = mapped_column(Text)
    method: Mapped[str | None] = mapped_column(String(8))   # text / ocr
    parsed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class SavedPlan(Base):
    """A portfolio plan the user saved: its inputs (to recompute later) and a snapshot."""
    __tablename__ = "saved_plans"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    params: Mapped[str] = mapped_column(Text)      # JSON of planner inputs
    snapshot: Mapped[str] = mapped_column(Text)    # JSON of the plan as saved
    notes: Mapped[str | None] = mapped_column(Text)


class Transaction(Base):
    """A trade the user actually made (buy or sell), optionally linked to a saved plan."""
    __tablename__ = "transactions"
    __table_args__ = (Index("ix_tx_symbol_date", "symbol", "trade_date"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_date: Mapped[date] = mapped_column(Date)
    symbol: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(4))            # BUY / SELL
    shares: Mapped[float] = mapped_column(Float)
    price: Mapped[float] = mapped_column(Float)              # PKR per share
    fees: Mapped[float] = mapped_column(Float, default=0.0)  # commission, CDC, taxes (PKR)
    plan_id: Mapped[int | None] = mapped_column(Integer, index=True)
    tranche_ref: Mapped[str | None] = mapped_column(String(40))   # "YYYY-MM-DD|SYMBOL" of a planned instalment
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Preference(Base):
    """Small JSON values the UI saves (course progress, last screen settings).

    Stored server-side so they survive the app starting on a different port or browser."""
    __tablename__ = "preferences"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class PriceSnapshot(Base):
    """One row per symbol per trading day, captured from the company quote panel."""
    __tablename__ = "price_snapshots"
    __table_args__ = (UniqueConstraint("symbol", "date", name="uq_price_symbol_date"),
                      Index("ix_price_symbol_date", "symbol", "date"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(16))
    date: Mapped[date] = mapped_column(Date)
    open: Mapped[float | None] = mapped_column(Float)
    high: Mapped[float | None] = mapped_column(Float)
    low: Mapped[float | None] = mapped_column(Float)
    close: Mapped[float | None] = mapped_column(Float)
    ldcp: Mapped[float | None] = mapped_column(Float)
    volume: Mapped[float | None] = mapped_column(Float)
    pe_ttm: Mapped[float | None] = mapped_column(Float)
    market_cap: Mapped[float | None] = mapped_column(Float)      # PKR (not thousands)
    shares: Mapped[float | None] = mapped_column(Float)
    free_float_pct: Mapped[float | None] = mapped_column(Float)
    week52_low: Mapped[float | None] = mapped_column(Float)
    week52_high: Mapped[float | None] = mapped_column(Float)
    ytd_change_pct: Mapped[float | None] = mapped_column(Float)
    one_year_change_pct: Mapped[float | None] = mapped_column(Float)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PriceHistory(Base):
    """Daily OHLCV from PSX's official Market Summary downloads (one file per trading day).

    Kept apart from ``price_snapshots`` (the latest quote with P/E, market cap, 52-week range),
    so years of plain price rows never hide those fields from the scoring.
    """
    __tablename__ = "price_history"
    __table_args__ = (UniqueConstraint("symbol", "date", name="uq_hist_symbol_date"),
                      Index("ix_hist_symbol_date", "symbol", "date"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(16))
    date: Mapped[date] = mapped_column(Date)
    open: Mapped[float | None] = mapped_column(Float)
    high: Mapped[float | None] = mapped_column(Float)
    low: Mapped[float | None] = mapped_column(Float)
    close: Mapped[float | None] = mapped_column(Float)
    volume: Mapped[float | None] = mapped_column(Float)
    ldcp: Mapped[float | None] = mapped_column(Float)


class HistoryDay(Base):
    """Which daily files were fetched: 'ok' (stored) or 'none' (weekend/holiday – no file)."""
    __tablename__ = "history_days"
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    status: Mapped[str] = mapped_column(String(8))
    rows: Mapped[int] = mapped_column(Integer, default=0)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Financial(Base):
    """Income-statement lines published on the company page (PKR thousands)."""
    __tablename__ = "financials"
    __table_args__ = (UniqueConstraint("symbol", "period_type", "fiscal_year", "quarter",
                                       name="uq_fin_period"),
                      Index("ix_fin_symbol", "symbol", "period_type"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(16))
    period_type: Mapped[str] = mapped_column(String(10))   # 'annual' | 'quarterly'
    fiscal_year: Mapped[int] = mapped_column(Integer)
    quarter: Mapped[int] = mapped_column(Integer, default=0)  # 0 for annual, 1..4 quarterly
    period_label: Mapped[str] = mapped_column(String(16))
    sales: Mapped[float | None] = mapped_column(Float)
    profit_after_tax: Mapped[float | None] = mapped_column(Float)
    eps: Mapped[float | None] = mapped_column(Float)
    derived: Mapped[int] = mapped_column(Integer, default=0)   # 1 = computed (e.g. Q4 = FY - 9M)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Ratio(Base):
    __tablename__ = "ratios"
    __table_args__ = (UniqueConstraint("symbol", "fiscal_year", name="uq_ratio_fy"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    fiscal_year: Mapped[int] = mapped_column(Integer)
    gross_margin: Mapped[float | None] = mapped_column(Float)
    net_margin: Mapped[float | None] = mapped_column(Float)
    eps_growth: Mapped[float | None] = mapped_column(Float)
    peg: Mapped[float | None] = mapped_column(Float)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ManualFundamental(Base):
    """Balance-sheet and dividend inputs the PSX page does not publish in HTML.

    Entered in the app (or CSV import) from annual reports: total equity and
    total debt in PKR thousands, dividend per share in PKR.
    """
    __tablename__ = "manual_fundamentals"
    __table_args__ = (UniqueConstraint("symbol", "fiscal_year", name="uq_manual_fy"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    fiscal_year: Mapped[int] = mapped_column(Integer)
    total_equity: Mapped[float | None] = mapped_column(Float)
    total_debt: Mapped[float | None] = mapped_column(Float)
    dps: Mapped[float | None] = mapped_column(Float)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Announcement(Base):
    __tablename__ = "announcements"
    __table_args__ = (UniqueConstraint("symbol", "date", "title", name="uq_ann"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    date: Mapped[date | None] = mapped_column(Date)
    category: Mapped[str | None] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)


class EtlRun(Base):
    __tablename__ = "etl_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    scope: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="running")
    message: Mapped[str | None] = mapped_column(Text)


# --- Engine / session ------------------------------------------------------
_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def get_engine(url: str | None = None) -> Engine:
    global _engine, _SessionLocal
    if _engine is None or url:
        url = url or config.DATABASE_URL
        kwargs: dict[str, Any] = {"future": True, "pool_pre_ping": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
        _engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):
            @event.listens_for(_engine, "connect")
            def _sqlite_pragmas(dbapi_conn, _):  # WAL lets API reads overlap ETL writes
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()
        _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def init_db(url: str | None = None) -> None:
    engine = get_engine(url)
    Base.metadata.create_all(engine)
    _migrate(engine)
    _seed_sectors()
    log.info("Database ready at %s", engine.url.render_as_string(hide_password=True))


def _migrate(engine: Engine) -> None:
    """Add columns introduced after a database was first created (create_all won't)."""
    added_cols = {"companies": {"face_value": "FLOAT"},
                  "balance_sheets": {"method": "VARCHAR(8)"}}
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, cols in added_cols.items():
            existing = {c["name"] for c in insp.get_columns(table)}
            for col, ddl in cols.items():
                if col not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
                    log.info("Migrated: added %s.%s", table, col)


@contextmanager
def session_scope() -> Iterator[Session]:
    get_engine()
    assert _SessionLocal is not None
    session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        log.exception("DB transaction rolled back")
        raise
    finally:
        session.close()


# --- Upserts ---------------------------------------------------------------
def _upsert(session: Session, model: type[Base], keys: dict[str, Any], values: dict[str, Any]) -> None:
    """Dialect-agnostic upsert on a natural key (select, then update or insert)."""
    obj = session.execute(select(model).filter_by(**keys)).scalar_one_or_none()
    clean = {k: v for k, v in values.items() if k not in keys}
    if obj is None:
        session.add(model(**keys, **clean))
    else:
        for k, v in clean.items():
            setattr(obj, k, v)


def _seed_sectors() -> None:
    _load_symbol_seed_csv()
    with session_scope() as s:
        for sector, symbols in config.SECTOR_SEED.items():
            for sym in symbols:
                existing = s.get(Company, sym)
                if existing is None:
                    s.add(Company(symbol=sym, sector=sector))
                elif not existing.sector:
                    existing.sector = sector


def _load_symbol_seed_csv() -> None:
    """Preload the bundled symbol/sector snapshot without overwriting newer scraped data."""
    path = config.SYMBOLS_SEED_CSV
    if not path.exists():
        log.info("No symbol seed file at %s", path)
        return
    try:
        seed = pd.read_csv(path, dtype={"symbol": str})
    except Exception:
        log.exception("Could not read symbol seed %s", path)
        return
    added = 0
    with session_scope() as s:
        for rec in seed.to_dict("records"):
            sym = str(rec.get("symbol") or "").strip().upper()
            if not sym:
                continue
            obj = s.get(Company, sym)
            if obj is None:
                obj = Company(symbol=sym)
                s.add(obj)
                added += 1
            if not obj.name and pd.notna(rec.get("name")):
                obj.name = rec["name"]
            if not obj.sector_verified and pd.notna(rec.get("sector")):
                obj.sector, obj.sector_verified = rec["sector"], 1
            if obj.shares_m is None and pd.notna(rec.get("shares_m")):
                obj.shares_m = float(rec["shares_m"])
            if obj.face_value is None and pd.notna(rec.get("face_value")):
                obj.face_value = float(rec["face_value"])
            obj.in_allshr = 1
    if added:
        log.info("Preloaded %d symbols from %s", added, path.name)


def export_symbol_seed(path=None) -> int:
    """Write the current symbol/sector map to the bundled seed CSV."""
    df = _read(select(Company.symbol, Company.name, Company.sector, Company.shares_m,
                      Company.face_value)
               .where(Company.in_allshr == 1).order_by(Company.symbol))
    df.to_csv(path or config.SYMBOLS_SEED_CSV, index=False)
    return len(df)


def upsert_companies(rows: Iterable[dict[str, Any]], mark_allshr: bool = False) -> int:
    n = 0
    with session_scope() as s:
        for r in rows:
            sym = r["symbol"]
            obj = s.get(Company, sym)
            if obj is None:
                obj = Company(symbol=sym)
                s.add(obj)
            if r.get("name"):
                obj.name = r["name"]
            if r.get("sector"):
                obj.sector = r["sector"]
                obj.sector_verified = 1
            if r.get("shares_m") is not None:
                obj.shares_m = r["shares_m"]
            if mark_allshr:
                obj.in_allshr = 1
            n += 1
    return n


def save_company_payload(symbol: str, payload: dict[str, Any]) -> None:
    """Persist everything parsed from a single company page in one transaction."""
    with session_scope() as s:
        profile = payload.get("profile") or {}
        comp = s.get(Company, symbol) or Company(symbol=symbol)
        s.add(comp)
        if profile.get("name"):
            comp.name = profile["name"]
        if profile.get("sector"):
            comp.sector = profile["sector"]
            comp.sector_verified = 1
        if profile.get("face_value"):
            comp.face_value = profile["face_value"]

        quote = payload.get("quote")
        if quote and quote.get("date"):
            _upsert(s, PriceSnapshot, {"symbol": symbol, "date": quote["date"]},
                    {k: v for k, v in quote.items() if k != "date"} | {"captured_at": datetime.utcnow()})

        for f in payload.get("financials", []):
            _upsert(s, Financial,
                    {"symbol": symbol, "period_type": f["period_type"],
                     "fiscal_year": f["fiscal_year"], "quarter": f["quarter"]},
                    {k: v for k, v in f.items() if k not in ("period_type", "fiscal_year", "quarter")})

        for r in payload.get("ratios", []):
            _upsert(s, Ratio, {"symbol": symbol, "fiscal_year": r["fiscal_year"]},
                    {k: v for k, v in r.items() if k != "fiscal_year"})

        for a in payload.get("announcements", []):
            _upsert(s, Announcement, {"symbol": symbol, "date": a["date"], "title": a["title"]},
                    {"category": a.get("category"), "url": a.get("url")})


def save_dividends(entries: list[dict[str, Any]]) -> tuple[int, list[str]]:
    """Match announcement company names to symbols and upsert. Returns (stored, unmatched names)."""
    from scraper import build_name_matcher  # local import keeps database free of HTTP deps

    names = _read(select(Company.symbol, Company.name).where(Company.name.is_not(None)))
    match = build_name_matcher(list(names.itertuples(index=False, name=None)))
    known = set(names.symbol)
    stored, unmatched = 0, set()
    with session_scope() as s:
        for e in entries:
            sym = match(e["company_name"])
            if sym not in known:
                sym = None
            if sym is None:
                unmatched.add(e["company_name"])
                continue
            keys = {"symbol": sym, "announce_date": e["announce_date"], "raw": e["raw"],
                    "kind": e["kind"], "tag": e["tag"]}
            vals = {k: e.get(k) for k in ("period_end", "period_code", "fiscal_year", "percent",
                                          "amount", "eps_reported", "agm_date",
                                          "book_closure_from", "book_closure_to")}
            _upsert(s, Dividend, keys, vals)
            stored += 1
    if unmatched:
        log.info("Dividend rows for %d unlisted/unmatched names skipped: %s",
                 len(unmatched), ", ".join(sorted(unmatched)[:10]))
    return stored, sorted(unmatched)


def get_dividends(symbols: list[str] | None = None) -> pd.DataFrame:
    """Dividend rows with a rupee DPS: stated amount, else percent × face value / 100.

    ``face_value_known`` is False where the company's face value hasn't been scraped yet,
    in which case the PSX norm of Rs 10 is assumed.
    """
    stmt = select(Dividend, Company.face_value).join(Company, Company.symbol == Dividend.symbol,
                                                     isouter=True)
    if symbols:
        stmt = stmt.where(Dividend.symbol.in_(symbols))
    df = _read(stmt.order_by(Dividend.symbol, Dividend.announce_date))
    if df.empty:
        return df.assign(dps=pd.Series(dtype=float), face_value_known=pd.Series(dtype=bool))
    df["face_value_known"] = df.face_value.notna()
    fv = df.face_value.fillna(10.0)
    df["dps"] = df.amount.where(df.amount.notna(), df.percent * fv / 100)
    for c in ("announce_date", "period_end", "agm_date", "book_closure_from", "book_closure_to"):
        df[c] = pd.to_datetime(df[c])
    return df


def save_balance_sheet(symbol: str, doc: dict[str, Any], values: dict[str, Any]) -> None:
    keys = {"symbol": symbol, "doc_url": doc["url"]}
    vals = {"title": doc.get("title"), "announce_date": doc.get("date"),
            "parsed_at": datetime.utcnow(), **values}
    with session_scope() as s:
        _upsert(s, BalanceSheetRecord, keys, vals)


def processed_report_urls(symbols: list[str]) -> set[str]:
    df = _read(select(BalanceSheetRecord.doc_url).where(BalanceSheetRecord.symbol.in_(symbols)))
    return set(df.doc_url)


def get_balance_sheets(symbols: list[str]) -> pd.DataFrame:
    df = _read(select(BalanceSheetRecord).where(BalanceSheetRecord.symbol.in_(symbols))
               .order_by(BalanceSheetRecord.symbol, BalanceSheetRecord.period_end.desc()))
    for c in ("period_end", "announce_date"):
        if c in df:
            df[c] = pd.to_datetime(df[c])
    return df


def latest_balance_sheets(symbols: list[str]) -> pd.DataFrame:
    """Newest successfully parsed balance sheet per symbol."""
    df = get_balance_sheets(symbols)
    if df.empty:
        return df
    ok = df[df.status == "parsed"].sort_values(["symbol", "period_end", "announce_date"])
    return ok.groupby("symbol").tail(1).reset_index(drop=True)


def save_plan(name: str, params: dict[str, Any], snapshot: dict[str, Any],
              notes: str | None = None) -> int:
    with session_scope() as s:
        plan = SavedPlan(name=name.strip() or "Untitled plan", params=json.dumps(params, default=str),
                         snapshot=json.dumps(snapshot, default=str), notes=notes)
        s.add(plan)
        s.flush()
        return plan.id


def list_plans() -> pd.DataFrame:
    return _read(select(SavedPlan.id, SavedPlan.name, SavedPlan.created_at, SavedPlan.updated_at,
                        SavedPlan.params, SavedPlan.snapshot, SavedPlan.notes)
                 .order_by(SavedPlan.updated_at.desc()))


def get_plan(plan_id: int) -> dict[str, Any] | None:
    with session_scope() as s:
        p = s.get(SavedPlan, plan_id)
        if p is None:
            return None
        return {"id": p.id, "name": p.name, "created_at": p.created_at, "updated_at": p.updated_at,
                "params": json.loads(p.params), "snapshot": json.loads(p.snapshot), "notes": p.notes}


def update_plan(plan_id: int, *, name: str | None = None, snapshot: dict[str, Any] | None = None,
                params: dict[str, Any] | None = None, notes: str | None = None) -> None:
    with session_scope() as s:
        p = s.get(SavedPlan, plan_id)
        if p is None:
            return
        if name is not None:
            p.name = name.strip() or p.name
        if snapshot is not None:
            p.snapshot = json.dumps(snapshot, default=str)
        if params is not None:
            p.params = json.dumps(params, default=str)
        if notes is not None:
            p.notes = notes
        p.updated_at = datetime.utcnow()


def delete_plan(plan_id: int) -> None:
    with session_scope() as s:
        p = s.get(SavedPlan, plan_id)
        if p is not None:
            s.delete(p)


TX_FIELDS = ("trade_date", "symbol", "side", "shares", "price", "fees", "plan_id", "tranche_ref", "notes")


def add_transaction(values: dict[str, Any]) -> int:
    with session_scope() as s:
        tx = Transaction(**{k: values.get(k) for k in TX_FIELDS})
        tx.symbol, tx.side, tx.fees = tx.symbol.upper(), tx.side.upper(), tx.fees or 0.0
        s.add(tx)
        s.flush()
        return tx.id


def update_transaction(tx_id: int, values: dict[str, Any]) -> bool:
    with session_scope() as s:
        tx = s.get(Transaction, tx_id)
        if tx is None:
            return False
        for k, v in values.items():
            if k in TX_FIELDS:
                setattr(tx, k, v.upper() if k in ("symbol", "side") and isinstance(v, str) else v)
        return True


def delete_transaction(tx_id: int) -> bool:
    with session_scope() as s:
        tx = s.get(Transaction, tx_id)
        if tx is None:
            return False
        s.delete(tx)
        return True


def get_transactions(plan_id: int | None = None, symbol: str | None = None) -> pd.DataFrame:
    stmt = select(Transaction)
    if plan_id is not None:
        stmt = stmt.where(Transaction.plan_id == plan_id)
    if symbol:
        stmt = stmt.where(Transaction.symbol == symbol.upper())
    df = _read(stmt.order_by(Transaction.trade_date, Transaction.id))
    if not df.empty:
        df["trade_date"] = pd.to_datetime(df.trade_date)
    return df


def latest_prices(symbols: list[str]) -> pd.DataFrame:
    """Most recent snapshot per symbol (close, date)."""
    px = get_prices(symbols)
    if px.empty:
        return px
    return px.sort_values("date").groupby("symbol").tail(1).set_index("symbol")


def get_prefs() -> dict[str, Any]:
    with session_scope() as s:
        return {p.key: json.loads(p.value) for p in s.execute(select(Preference)).scalars()}


def get_pref(key: str, default: Any = None) -> Any:
    with session_scope() as s:
        p = s.get(Preference, key)
        return json.loads(p.value) if p else default


def set_pref(key: str, value: Any) -> None:
    with session_scope() as s:
        p = s.get(Preference, key)
        if p is None:
            s.add(Preference(key=key, value=json.dumps(value)))
        else:
            p.value = json.dumps(value)
            p.updated_at = datetime.utcnow()


def dividends_loaded() -> bool:
    """True once the announcements feed has been loaded at least once."""
    with get_engine().connect() as conn:
        return conn.execute(select(Dividend.id).limit(1)).first() is not None


def symbols_missing_face_value(symbols: list[str]) -> list[str]:
    df = _read(select(Company.symbol).where(Company.symbol.in_(symbols),
                                            Company.face_value.is_(None)))
    return df.symbol.tolist()


def upsert_manual_fundamentals(df: pd.DataFrame) -> int:
    n = 0
    with session_scope() as s:
        for rec in df.to_dict("records"):
            sym = str(rec.get("symbol") or "").strip().upper()
            fy = rec.get("fiscal_year")
            if not sym or pd.isna(fy):
                continue
            vals = {c: (None if pd.isna(rec.get(c)) else float(rec[c]))
                    for c in ("total_equity", "total_debt", "dps")}
            _upsert(s, ManualFundamental, {"symbol": sym, "fiscal_year": int(fy)}, vals)
            n += 1
    return n


def start_run(scope: str) -> int:
    with session_scope() as s:
        run = EtlRun(scope=scope)
        s.add(run)
        s.flush()
        return run.id


def finish_run(run_id: int, status: str, message: str = "") -> None:
    with session_scope() as s:
        run = s.get(EtlRun, run_id)
        if run:
            run.status, run.message, run.finished_at = status, message[:4000], datetime.utcnow()


# --- Read helpers (return DataFrames for analytics/UI) -----------------------
def _read(stmt) -> pd.DataFrame:
    with get_engine().connect() as conn:
        return pd.read_sql(stmt, conn)


def get_sectors() -> list[str]:
    df = _read(select(Company.sector).where(Company.sector.is_not(None)).distinct())
    return sorted(df["sector"].dropna().tolist())


def get_companies(sector: str | None = None) -> pd.DataFrame:
    stmt = select(Company)
    if sector:
        stmt = stmt.where(Company.sector == sector)
    return _read(stmt.order_by(Company.symbol))


def get_financials(symbols: list[str]) -> pd.DataFrame:
    return _read(select(Financial).where(Financial.symbol.in_(symbols)))


def get_ratios(symbols: list[str]) -> pd.DataFrame:
    return _read(select(Ratio).where(Ratio.symbol.in_(symbols)))


def get_prices(symbols: list[str]) -> pd.DataFrame:
    df = _read(select(PriceSnapshot).where(PriceSnapshot.symbol.in_(symbols))
               .order_by(PriceSnapshot.symbol, PriceSnapshot.date))
    if not df.empty:
        df["date"] = pd.to_datetime(df["date"])
    return df


def save_history_day(day: date, rows: list[dict[str, Any]], status: str = "ok") -> None:
    """Replace one trading day's prices (idempotent – re-downloading a day is harmless)."""
    with session_scope() as s:
        s.execute(delete(PriceHistory).where(PriceHistory.date == day))
        if rows:
            s.execute(insert(PriceHistory), [{"date": day, **r} for r in rows])
        obj = s.get(HistoryDay, day) or HistoryDay(date=day)
        obj.status, obj.rows, obj.fetched_at = status, len(rows), datetime.utcnow()
        s.add(obj)


def history_days_done() -> set[date]:
    with session_scope() as s:
        return set(s.execute(select(HistoryDay.date)).scalars())


def history_summary() -> dict[str, Any]:
    with session_scope() as s:
        first, last, days = s.execute(
            select(func.min(HistoryDay.date), func.max(HistoryDay.date), func.count())
            .where(HistoryDay.status == "ok")).one()
        symbols = s.execute(select(func.count(func.distinct(PriceHistory.symbol)))).scalar_one()
    return {"first": first.isoformat() if first else None, "last": last.isoformat() if last else None,
            "days": int(days or 0), "symbols": int(symbols or 0)}


def get_history(symbols: list[str], start: date | None = None) -> pd.DataFrame:
    stmt = select(PriceHistory.symbol, PriceHistory.date, PriceHistory.close, PriceHistory.volume) \
        .where(PriceHistory.symbol.in_(symbols))
    if start:
        stmt = stmt.where(PriceHistory.date >= start)
    df = _read(stmt.order_by(PriceHistory.symbol, PriceHistory.date))
    if not df.empty:
        df["date"] = pd.to_datetime(df["date"])
    return df


def get_manual_fundamentals(symbols: list[str] | None = None) -> pd.DataFrame:
    stmt = select(ManualFundamental.symbol, ManualFundamental.fiscal_year,
                  ManualFundamental.total_equity, ManualFundamental.total_debt,
                  ManualFundamental.dps)
    if symbols:
        stmt = stmt.where(ManualFundamental.symbol.in_(symbols))
    return _read(stmt.order_by(ManualFundamental.symbol, ManualFundamental.fiscal_year))


def get_announcements(symbols: list[str], limit: int = 50) -> pd.DataFrame:
    return _read(select(Announcement).where(Announcement.symbol.in_(symbols))
                 .order_by(Announcement.date.desc()).limit(limit))


def get_runs(limit: int = 20) -> pd.DataFrame:
    return _read(select(EtlRun).order_by(EtlRun.id.desc()).limit(limit))
