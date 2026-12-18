"""Load: orchestrates scraper -> database. Used by the API background jobs and as a CLI.

CLI examples (schedule one daily after market close to build price history):
    python etl.py --sector CEMENT
    python etl.py --symbols LUCK DGKC MLCF
    python etl.py --discover            # refresh ALLSHR symbol list only
    python etl.py --discover --all      # symbol list + every company page (slow, ~10 min)
"""
from __future__ import annotations

import argparse
import logging
import time
from datetime import date
from dataclasses import dataclass, field
from typing import Callable

import pandas as pd

import config
import database as db
from scraper import PSXClient, ScraperError

log = logging.getLogger(__name__)

ProgressCB = Callable[[int, int, str], None]


@dataclass
class EtlResult:
    succeeded: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    symbols_discovered: int = 0
    dividends_stored: int | None = None
    reports: dict[str, str] = field(default_factory=dict)

    @property
    def summary(self) -> str:
        parts = [f"{len(self.succeeded)} companies loaded"]
        if self.symbols_discovered:
            parts.insert(0, f"{self.symbols_discovered} symbols discovered")
        if self.dividends_stored is not None:
            parts.append(f"{self.dividends_stored} dividend records refreshed")
        if self.reports:
            n_ok = sum(v == "parsed" for v in self.reports.values())
            parts.append(f"{n_ok} new balance sheets parsed")
        if self.failed:
            parts.append(f"{len(self.failed)} failed ({', '.join(self.failed)})")
        return "; ".join(parts)


def _noop(i: int, n: int, msg: str) -> None:  # default progress callback
    log.info("[%d/%d] %s", i, n, msg)


def discover_symbols(client: PSXClient | None = None, progress: ProgressCB = _noop) -> int:
    client = client or PSXClient()
    progress(0, 1, "Fetching ALLSHR constituents…")
    rows = client.fetch_allshr()
    n = db.upsert_companies(rows, mark_allshr=True)
    progress(1, 1, f"Stored {n} symbols from ALLSHR")
    return n


def load_dividends(client: PSXClient | None = None, progress: ProgressCB = _noop) -> int:
    """Refresh declared dividends/bonuses for every listed company (one request)."""
    client = client or PSXClient()
    progress(0, 1, "Fetching dividend announcements from psx.com.pk…")
    entries = client.fetch_financial_announcements()
    stored, unmatched = db.save_dividends(entries)
    progress(1, 1, f"Stored {stored} dividend/bonus records"
                   + (f" ({len(unmatched)} unlisted names skipped)" if unmatched else ""))
    return stored


_parser_pool = None


def _parse_report(path) -> dict:
    """Parse a report PDF in a separate worker process.

    PDF text extraction and OCR are CPU-bound Python; run in the server process they hold the GIL
    and make every screen of the app crawl during a background refresh. One long-lived worker
    keeps the OCR model loaded between reports. Falls back to in-process parsing if the worker
    can't start (e.g. a locked-down machine).
    """
    global _parser_pool
    import reports
    from concurrent.futures import ProcessPoolExecutor
    from concurrent.futures.process import BrokenProcessPool

    try:
        if _parser_pool is None:
            _parser_pool = ProcessPoolExecutor(max_workers=1)
        return _parser_pool.submit(reports.extract_to_dict, str(path)).result()
    except (BrokenProcessPool, OSError, RuntimeError) as exc:
        log.warning("Report worker unavailable (%s); parsing in-process", exc)
        _parser_pool = None
        return reports.extract_to_dict(str(path))


def load_reports(symbols: list[str], client: PSXClient | None = None, progress: ProgressCB = _noop,
                 per_symbol: int = 1, keep_pdfs: bool = False,
                 reparse: bool = False) -> dict[str, str]:
    """Download each company's newest report PDF(s) and parse the balance sheet.

    Already-processed documents are skipped, so repeat runs only fetch new reports.
    Returns {symbol: status}.
    """
    import reports  # pdfplumber is only needed here

    client = client or PSXClient()
    done = set() if reparse else db.processed_report_urls(symbols)
    ann = db.get_announcements(symbols, limit=100_000)
    out: dict[str, str] = {}
    for i, sym in enumerate(symbols, start=1):
        a = ann[(ann.symbol == sym) & ann.url.fillna("").str.lower().str.endswith(".pdf")
                & ann.title.apply(reports.is_report_title)].sort_values("date", ascending=False)
        todo = [r for r in a.itertuples() if r.url not in done][:per_symbol]
        if a.empty:
            out[sym] = "no report link"
        for doc in todo:
            progress(i - 1, len(symbols), f"{sym}: reading report {doc.title[:60]}…")
            dest = reports.REPORTS_DIR / doc.url.rsplit("/", 1)[-1]
            try:
                time.sleep(client.delay)  # same politeness as page requests
                reports.download_pdf(client, doc.url, dest)
                values = _parse_report(dest)
            except Exception as exc:
                log.warning("Report parse failed for %s (%s): %s", sym, doc.url, exc)
                values = {"status": "error", "note": f"{type(exc).__name__}: {exc}"[:500]}
            finally:
                if not keep_pdfs:
                    dest.unlink(missing_ok=True)
            db.save_balance_sheet(sym, {"url": doc.url, "title": doc.title, "date": doc.date}, values)
            out[sym] = values["status"]
            msg = values["status"]
            if values["status"] == "parsed":
                msg += f" – equity Rs {values['total_equity'] / 1e6:,.1f}B, debt Rs {values['total_debt'] / 1e6:,.1f}B"
            progress(i, len(symbols), f"{sym}: balance sheet {msg}")
        if not todo and sym not in out:
            out[sym] = "up to date"
    return out


def load_companies(symbols: list[str], client: PSXClient | None = None,
                   progress: ProgressCB = _noop) -> EtlResult:
    """Extract, transform and load each company page. Failures are isolated per symbol."""
    client = client or PSXClient()
    result = EtlResult()
    total = len(symbols)
    for i, sym in enumerate(symbols, start=1):
        progress(i - 1, total, f"Fetching {sym}…")
        try:
            payload = client.fetch_company(sym)
            db.save_company_payload(sym, payload)
            q = payload.get("quote") or {}
            progress(i, total, f"{sym}: {len(payload['financials'])} periods, "
                               f"{len(payload['ratios'])} ratio years, close={q.get('close')}")
            result.succeeded.append(sym)
        except ScraperError as exc:
            log.warning("ETL failed for %s: %s", sym, exc)
            result.failed[sym] = str(exc)
            progress(i, total, f"⚠️ {sym}: {exc}")
        except Exception as exc:  # keep the batch going; record and log unexpected errors
            log.exception("Unexpected ETL error for %s", sym)
            result.failed[sym] = f"{type(exc).__name__}: {exc}"
            progress(i, total, f"❌ {sym}: {exc}")
    return result


def _phase(progress: ProgressCB, lo: float, hi: float) -> ProgressCB:
    """Map one phase's own i/n progress onto [lo, hi] of the whole run, so the bar never goes back."""
    scale = 1000

    def cb(i: int, n: int, msg: str) -> None:
        frac = min(max(i / max(n, 1), 0.0), 1.0)
        progress(int((lo + (hi - lo) * frac) * scale), scale, msg)
    return cb


def load_price_history(start: date, end: date | None = None, client: PSXClient | None = None,
                       progress: ProgressCB = _noop, max_days: int | None = None) -> dict[str, int]:
    """Download PSX's official daily Market Summary files for every weekday in [start, end].

    Days already fetched are skipped, so this is resumable and cheap to re-run. Only listed
    companies are stored. Weekdays without a file are holidays; they are remembered once they
    are a few days old (a recent day may simply not be published yet).
    """
    client = client or PSXClient()
    end = end or date.today()
    done = db.history_days_done()
    listed = set(db.get_companies().symbol)
    days = [d.date() for d in pd.bdate_range(start, end) if d.date() not in done]
    if max_days is not None:
        days = days[-max_days:]
    stats = {"fetched": 0, "holidays": 0, "rows": 0, "failed": 0}
    for i, day in enumerate(days, start=1):
        progress(i - 1, len(days), f"Prices for {day:%d %b %Y}…")
        try:
            rows = client.fetch_market_summary(day)
        except ScraperError as exc:
            log.warning("Market summary %s failed: %s", day, exc)
            stats["failed"] += 1
            continue
        if rows is None:
            if (date.today() - day).days > 3:
                db.save_history_day(day, [], status="none")
            stats["holidays"] += 1
        else:
            keep = [r for r in rows if r["symbol"] in listed]
            db.save_history_day(day, keep)
            stats["fetched"] += 1
            stats["rows"] += len(keep)
        progress(i, len(days), f"{day:%d %b %Y}: {'no trading' if rows is None else f'{len(rows)} symbols'}")
    return stats


def run_etl(symbols: list[str], discover: bool = False, progress: ProgressCB = _noop,
            dividends: bool = True, reports: bool = True) -> EtlResult:
    """Full pipeline with run bookkeeping in the ``etl_runs`` table."""
    db.init_db()
    run_id = db.start_run(scope=("discover+" if discover else "") + ",".join(symbols))
    client = PSXClient()
    discovered = 0
    try:
        # Share of the progress bar per phase: companies, then dividends, then report PDFs.
        end_co = 0.6 if reports else 0.9
        if discover:
            discovered = discover_symbols(client, _phase(progress, 0.0, 0.05))
        result = load_companies(symbols, client, _phase(progress, 0.05 if discover else 0.0, end_co)) if symbols else EtlResult()
        result.symbols_discovered = discovered
        if dividends:
            try:
                result.dividends_stored = load_dividends(client, _phase(progress, end_co, end_co + 0.05))
            except Exception as exc:  # dividends are a separate site; don't fail the run
                log.warning("Dividend refresh failed: %s", exc)
                result.failed["dividends"] = str(exc)
                progress(1, 1, f"⚠️ Dividend refresh failed: {exc}")
        if reports and result.succeeded:
            try:
                rep = load_reports(result.succeeded, client, _phase(progress, end_co + 0.05, 1.0))
                result.reports = {k: v for k, v in rep.items() if v not in ("up to date",)}
            except Exception as exc:  # PDF parsing must never break the price/financials load
                log.warning("Report extraction failed: %s", exc)
                progress(1, 1, f"⚠️ Report extraction failed: {exc}")
        status = "success" if not result.failed else ("partial" if result.succeeded else "failed")
        db.finish_run(run_id, status, result.summary)
        return result
    except Exception as exc:
        db.finish_run(run_id, "failed", f"{type(exc).__name__}: {exc}")
        raise


def main() -> None:
    config.setup_logging()
    ap = argparse.ArgumentParser(description="PSX ETL runner")
    ap.add_argument("--sector", help="Load all known symbols of a sector, e.g. CEMENT")
    ap.add_argument("--symbols", nargs="*", default=[], help="Explicit symbols to load")
    ap.add_argument("--discover", action="store_true", help="Refresh symbol list from ALLSHR")
    ap.add_argument("--all", action="store_true", help="Load every known company (slow)")
    ap.add_argument("--export-seed", action="store_true",
                    help="Write symbols_seed.csv from the database afterwards")
    ap.add_argument("--no-reports", action="store_true",
                    help="Skip downloading/parsing report PDFs for balance sheets")
    ap.add_argument("--reparse-reports", action="store_true",
                    help="Re-download and re-parse the latest report PDF for the given symbols")
    ap.add_argument("--dividends", action="store_true",
                    help="Refresh dividends and fetch face values for every dividend payer")
    args = ap.parse_args()
    if args.dividends:
        db.init_db()
        load_dividends()
        payers = db.get_dividends().symbol.unique().tolist()
        missing = db.symbols_missing_face_value(payers)
        print(f"Fetching face value for {len(missing)} dividend payers…")
        print(run_etl(missing, dividends=False, reports=False).summary)
        if args.export_seed:
            print(f"Exported {db.export_symbol_seed()} symbols")
        return
    if args.export_seed and not (args.sector or args.symbols or args.all or args.discover):
        db.init_db()
        print(f"Exported {db.export_symbol_seed()} symbols")
        return

    db.init_db()
    symbols = [s.upper() for s in args.symbols]
    if args.reparse_reports:
        if args.sector:
            symbols += db.get_companies(args.sector.upper())["symbol"].tolist()
        print(load_reports(sorted(set(symbols)), reparse=True))
        return
    if args.sector:
        symbols += db.get_companies(args.sector.upper())["symbol"].tolist()
    if args.all:
        if args.discover:
            discover_symbols()
            args.discover = False
        symbols = db.get_companies()["symbol"].tolist()
    res = run_etl(sorted(set(symbols)), discover=args.discover, reports=not args.no_reports)
    print(res.summary)
    if args.export_seed:
        print(f"Exported {db.export_symbol_seed()} symbols to {config.SYMBOLS_SEED_CSV.name}")


if __name__ == "__main__":
    main()
