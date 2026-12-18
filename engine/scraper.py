"""Extract + Transform: fetch PSX Data Portal pages and parse them into clean records.

Only the public, server-rendered HTML pages are used:
  * /indices/ALLSHR       -> every listed symbol, name and share count
  * /company/<SYMBOL>     -> sector, quote panel, financials, ratios, announcements

Parsing functions are pure (HTML string in, dicts out) so they can be unit-tested
without network access. ``PSXClient`` adds retries, timeouts and a polite delay.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime
from typing import Any
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import config

log = logging.getLogger(__name__)

_NUM_RE = re.compile(r"-?\(?\d[\d,]*\.?\d*\)?")


class ScraperError(RuntimeError):
    """Raised when a page cannot be fetched or has an unexpected structure."""


# --- Generic value cleaning ------------------------------------------------
def parse_number(text: str | None) -> float | None:
    """'1,234.50' -> 1234.5, '(56.08)' -> -56.08, '30.00%' -> 30.0, '-'/'' -> None."""
    if text is None:
        return None
    t = text.strip().replace("Rs.", "").replace("%", "").replace("\xa0", " ").strip()
    if not t or t in {"-", "--", "N/A", "n/a"}:
        return None
    m = _NUM_RE.search(t)
    if not m:
        return None
    raw = m.group(0)
    neg = raw.startswith("(") and raw.endswith(")") or raw.startswith("-")
    try:
        val = float(raw.strip("()-").replace(",", ""))
    except ValueError:
        return None
    return -val if neg else val


def parse_range(text: str | None) -> tuple[float | None, float | None]:
    nums = [parse_number(n) for n in _NUM_RE.findall(text or "")]
    nums = [n for n in nums if n is not None]
    return (nums[0], nums[1]) if len(nums) >= 2 else (None, None)


def parse_date(text: str | None) -> date | None:
    if not text:
        return None
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _label_key(text: str) -> str:
    return re.sub(r"[^a-z0-9/]+", " ", text.lower()).strip()


def _table_rows(table: Tag) -> list[list[str]]:
    return [[c.get_text(" ", strip=True) for c in tr.select("th,td")] for tr in table.select("tr")]


# --- ALLSHR index ------------------------------------------------------------
def parse_allshr(html: str) -> list[dict[str, Any]]:
    """Return [{symbol, name, shares_m}] for every constituent of the ALLSHR index."""
    soup = BeautifulSoup(html, "lxml")
    table = soup.select_one("table.tbl") or soup.find("table")
    if table is None:
        raise ScraperError("ALLSHR page has no table – layout may have changed")
    headers = [h.get_text(" ", strip=True).upper() for h in table.select("thead th")]
    shares_idx = headers.index("SHARES (M)") if "SHARES (M)" in headers else None

    out: list[dict[str, Any]] = []
    for tr in table.select("tbody tr"):
        tds = tr.find_all("td")
        if len(tds) < 2:
            continue
        link = tds[0].find("a", href=True)
        symbol = (link["href"].rstrip("/").split("/")[-1] if link else tds[0].get_text(strip=True))
        symbol = symbol.strip().upper()
        if not symbol:
            continue
        shares_m = None
        if shares_idx is not None and shares_idx < len(tds):
            raw = tds[shares_idx].get("data-order")
            shares_m = (float(raw) / 1e6) if raw else parse_number(tds[shares_idx].get_text())
        out.append({"symbol": symbol, "name": tds[1].get_text(" ", strip=True), "shares_m": shares_m})
    log.info("Parsed %d symbols from ALLSHR", len(out))
    return out


# --- Company page --------------------------------------------------------------
def _parse_stats(soup: BeautifulSoup) -> dict[str, list[str]]:
    """Collect every stats label -> [values in page order] (first = regular market)."""
    stats: dict[str, list[str]] = {}
    for item in soup.select(".stats_item"):
        lab, val = item.select_one(".stats_label"), item.select_one(".stats_value")
        if lab and val:
            stats.setdefault(_label_key(lab.get_text(" ", strip=True)), []).append(
                val.get_text(" ", strip=True))
    return stats


def _first(stats: dict[str, list[str]], *prefixes: str) -> str | None:
    for p in prefixes:
        for k, vals in stats.items():
            if k.startswith(p) and vals:
                return vals[0]
    return None


def parse_quote(soup: BeautifulSoup) -> dict[str, Any]:
    stats = _parse_stats(soup)
    details = soup.select_one(".quote__details")
    as_of = None
    if details:
        m = re.search(r"As of \w+,\s*([A-Za-z]{3,9} \d{1,2}, \d{4})", details.get_text(" ", strip=True))
        as_of = parse_date(m.group(1)) if m else None

    close_el = soup.select_one(".quote__close")
    wk_lo, wk_hi = parse_range(_first(stats, "52 week range"))
    mcap_k = parse_number(_first(stats, "market cap"))
    free_float = stats.get("free float", [])
    ff_pct = next((parse_number(v) for v in free_float if "%" in v), None)

    return {
        "date": as_of,
        "close": parse_number(close_el.get_text()) if close_el else None,
        "open": parse_number(_first(stats, "open")),
        "high": parse_number(_first(stats, "high")),
        "low": parse_number(_first(stats, "low")),
        "ldcp": parse_number(_first(stats, "ldcp")),
        "volume": parse_number(_first(stats, "volume")),
        "pe_ttm": parse_number(_first(stats, "p/e ratio")),
        "market_cap": mcap_k * 1000 if mcap_k is not None else None,  # page shows PKR '000
        "shares": parse_number(_first(stats, "shares")),
        "free_float_pct": ff_pct,
        "week52_low": wk_lo,
        "week52_high": wk_hi,
        "ytd_change_pct": parse_number(_first(stats, "ytd change")),
        "one_year_change_pct": parse_number(_first(stats, "1 year change")),
    }


def _period_from_header(h: str) -> tuple[str, int, int] | None:
    """'2026' -> ('annual', 2026, 0); 'Q1 2027' -> ('quarterly', 2027, 1)."""
    h = h.strip().upper()
    if m := re.fullmatch(r"Q([1-4])\s*(\d{4})", h):
        return "quarterly", int(m.group(2)), int(m.group(1))
    if m := re.fullmatch(r"(?:FY\s*)?(\d{4})", h):
        return "annual", int(m.group(1)), 0
    return None


def _financial_field(label: str) -> str | None:
    k = _label_key(label)
    if k.startswith("eps") or "per share" in k:
        return "eps"
    if "profit" in k:
        return "profit_after_tax"
    if any(w in k for w in ("sales", "revenue", "income", "mark up", "markup", "turnover")):
        return "sales"
    return None


def parse_financials(soup: BeautifulSoup) -> list[dict[str, Any]]:
    section = soup.find(id="financials")
    if section is None:
        return []
    records: dict[tuple, dict[str, Any]] = {}
    for table in section.find_all("table"):
        rows = _table_rows(table)
        if len(rows) < 2:
            continue
        periods = [_period_from_header(h) for h in rows[0][1:]]
        for row in rows[1:]:
            field = _financial_field(row[0]) if row else None
            if not field:
                continue
            for period, cell in zip(periods, row[1:]):
                if period is None:
                    continue
                ptype, fy, q = period
                rec = records.setdefault(period, {
                    "period_type": ptype, "fiscal_year": fy, "quarter": q,
                    "period_label": f"Q{q} FY{fy}" if q else f"FY{fy}",
                })
                rec.setdefault(field, parse_number(cell))
    return list(records.values())


_RATIO_FIELDS = {"gross": "gross_margin", "net profit": "net_margin",
                 "eps growth": "eps_growth", "peg": "peg"}


def parse_ratios(soup: BeautifulSoup) -> list[dict[str, Any]]:
    section = soup.find(id="ratios")
    table = section.find("table") if section else None
    if table is None:
        return []
    rows = _table_rows(table)
    years = [_period_from_header(h) for h in rows[0][1:]]
    out: dict[int, dict[str, Any]] = {}
    for row in rows[1:]:
        key = _label_key(row[0])
        field = next((f for frag, f in _RATIO_FIELDS.items() if frag in key), None)
        if not field:
            continue
        for period, cell in zip(years, row[1:]):
            if period and period[0] == "annual":
                out.setdefault(period[1], {"fiscal_year": period[1]})[field] = parse_number(cell)
    return list(out.values())


def parse_announcements(soup: BeautifulSoup, base_url: str = config.PSX_BASE) -> list[dict[str, Any]]:
    section = soup.find(id="announcements")
    if section is None:
        return []
    tab_names = [t.get("data-name") or t.get_text(strip=True) for t in section.select(".tabs__list__item")]
    out = []
    for i, table in enumerate(section.find_all("table")):
        category = tab_names[i] if i < len(tab_names) else "Other"
        for tr in table.select("tbody tr") or table.select("tr")[1:]:
            tds = tr.find_all("td")
            if len(tds) < 2:
                continue
            d = parse_date(tds[0].get_text(strip=True))
            title = tds[1].get_text(" ", strip=True)
            # Rows have a 'View' (javascript:) image link and a real PDF link; prefer the PDF.
            anchors = [a for a in tr.find_all("a", href=True)
                       if not a["href"].lower().startswith("javascript")]
            link = next((a for a in anchors if a["href"].lower().endswith(".pdf")),
                        anchors[0] if anchors else None)
            if not title:
                continue
            out.append({"date": d, "title": title, "category": category,
                        "url": urljoin(base_url, link["href"]) if link else None})
    return out


def parse_company_page(html: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "lxml")
    name_el, sector_el = soup.select_one(".quote__name"), soup.select_one(".quote__sector")
    if name_el is None and soup.find(id="financials") is None:
        raise ScraperError("Company page has no quote or financials section (bad symbol?)")
    return {
        "profile": {
            "name": name_el.get_text(" ", strip=True) if name_el else None,
            "sector": sector_el.get_text(" ", strip=True).upper() if sector_el else None,
            "face_value": parse_number(_first(_parse_stats(soup), "face value")),
        },
        "quote": parse_quote(soup),
        "financials": parse_financials(soup),
        "ratios": parse_ratios(soup),
        "announcements": parse_announcements(soup),
    }


# --- Financial announcements (dividends) -------------------------------------------
_FY_END_OFFSET = {"YR": 0, "HYR": 6, "IQ": 9, "IIQ": 6, "IIIQ": 3}  # months to fiscal year-end
_SEGMENT_SPLIT = re.compile(r"\s+-\s+(?=[\d=RD])", re.I)


def _dmy(text: str | None) -> date | None:
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", text or "")
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def fiscal_year_for(period_end: date | None, code: str | None) -> int | None:
    """Map a reporting period end to the PSX fiscal-year label (FY = year the FY ends)."""
    if period_end is None:
        return None
    months = _FY_END_OFFSET.get((code or "").upper(), 0)
    m = period_end.month + months
    return period_end.year + (m - 1) // 12


def parse_payout_text(text: str) -> list[dict[str, Any]]:
    """'250%(F) (D)' / '20%(i) (D)' / '10% (B) - 15%(i) (D)' / 'Rs.5 (D)' -> entries.

    Returns [{kind: 'D'|'B', tag: 'F'|'i'|'ii'|…, percent, amount}] where ``percent`` is of
    face value and ``amount`` is an absolute rupee DPS when PSX states one. Rights are skipped.
    """
    text = (text or "").strip()
    if not text or text == "-":
        return []
    out = []
    for seg in _SEGMENT_SPLIT.split(text):
        up = seg.upper()
        if "(R)" in up or "PREMIUM" in up:
            continue
        kind = "B" if "(B)" in up else "D"
        tag_m = re.search(r"[\(\)]\s*(F|IV|III|II|I)\s*\)", seg, re.I)
        tag = tag_m.group(1) if tag_m else None
        tag = "F" if tag and tag.upper() == "F" else (tag.lower() if tag else None)
        rs = re.search(r"RS\.?\s*([\d.]+)", seg, re.I)
        pct = re.search(r"([\d.]+)\s*%?", seg.split("RS")[0] if rs else seg)
        entry = {"kind": kind, "tag": tag, "percent": None, "amount": None}
        if rs:
            entry["amount"] = parse_number(rs.group(1))
        elif pct:
            entry["percent"] = parse_number(pct.group(1))
        if entry["percent"] or entry["amount"]:
            out.append(entry)
    return out


def parse_financial_announcements(html: str) -> list[dict[str, Any]]:
    """Rows of the PSX 'Financial Announcements' table that declare a dividend or bonus."""
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table")
    if table is None:
        raise ScraperError("Financial announcements page has no table – layout may have changed")
    out, current_date = [], None
    for tr in table.find_all("tr"):
        cells = tr.find_all(["td", "th"])
        if len(cells) == 1:  # date group header, e.g. 'Nov 11, 2026'
            current_date = parse_date(cells[0].get_text(" ", strip=True)) or current_date
            continue
        tds = [c.get_text(" ", strip=True) for c in tr.find_all("td")]
        if len(tds) < 9:
            continue
        entries = parse_payout_text(tds[3])
        if not entries:
            continue
        period_end = _dmy(tds[2])
        code_m = re.search(r"\(([A-Z]+)\)", tds[2])
        code = code_m.group(1) if code_m else None
        closure = re.findall(r"\d{2}/\d{2}/\d{4}", tds[8])
        for e in entries:
            out.append({
                "company_name": tds[0], "announce_date": current_date, "period_end": period_end,
                "period_code": code, "fiscal_year": fiscal_year_for(period_end, code),
                "raw": tds[3], "eps_reported": parse_number(tds[6]),
                "agm_date": _dmy(tds[7]),
                "book_closure_from": _dmy(closure[0]) if closure else None,
                "book_closure_to": _dmy(closure[-1]) if closure else None,
                **e,
            })
    log.info("Parsed %d dividend/bonus entries from financial announcements", len(out))
    return out


def normalize_company_name(name: str) -> str:
    """Normalise names so 'Meezan Bank Limited XD' matches 'Meezan Bank Limited'."""
    n = name.lower().replace("&", " and ")
    n = re.sub(r"\b(xd|xb|xr|xw|nc|spot|def)\b", " ", n)
    n = re.sub(r"\bltd\b\.?", "limited", n)
    n = re.sub(r"\(pvt\)|\(private\)", " ", n)
    n = re.sub(r"[^a-z0-9]+", " ", n)
    n = re.sub(r"^the\s+", "", n.strip())
    return re.sub(r"\s+", " ", n).strip()


_ABBREVIATIONS = {"int": "international", "intl": "international", "packag": "packaging",
                  "co": "company", "corp": "corporation", "pak": "pakistan", "inds": "industries",
                  "ind": "industries", "mills": "mills"}


def _core_name(name: str) -> str:
    n = normalize_company_name(name)
    n = re.sub(r"limited$", "", n).strip()            # 'spellimited' -> 'spel'
    words = [_ABBREVIATIONS.get(w, w) for w in n.split() if w not in {"limited", "company"}]
    return " ".join(w.rstrip("s") for w in words)      # 'automobiles' ~ 'automobile'


def build_name_matcher(companies: list[tuple[str, str]]):
    """Return ``match(name) -> symbol | None`` for announcement names.

    Tries, in order: configured aliases, exact normalised name, core name (no 'limited',
    abbreviations expanded, plurals folded), a unique prefix match, then a close fuzzy match.
    """
    import difflib

    exact, core = {}, {}
    for sym, name in companies:
        exact.setdefault(normalize_company_name(name), sym)
        core.setdefault(_core_name(name), sym)
    aliases = {normalize_company_name(k): v for k, v in config.COMPANY_NAME_ALIASES.items()}
    core_keys = list(core)

    def match(name: str) -> str | None:
        n = normalize_company_name(name)
        if n in aliases:
            return aliases[n]
        if re.search(r"\b(etf|pref|preference)\b", n):  # separate instruments, not the ordinary share
            return None
        if n in exact:
            return exact[n]
        c = _core_name(name)
        if c in core:
            return core[c]
        if len(c.split()) >= 2:
            pref = [k for k in core_keys if k.startswith(c + " ") or c.startswith(k + " ")]
            if len(pref) == 1:
                return core[pref[0]]
        close = difflib.get_close_matches(c, core_keys, n=1, cutoff=0.9)
        return core[close[0]] if close else None

    return match


# --- Official daily Market Summary (price history) ------------------------------------
def _num_or_none(v: str) -> float | None:
    v = v.strip().replace(",", "")
    try:
        return float(v) if v else None
    except ValueError:
        return None


def parse_market_summary(content: bytes) -> list[dict[str, Any]]:
    """Parse PSX's daily Market Summary (Closing) download.

    The file is a ZIP (despite the .Z name) holding one text file with a line per symbol:
    ``20NOV2026|LUCK|0804|Lucky Cement|open|high|low|close|volume|previous close|||``.
    """
    import io
    import zipfile

    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise ScraperError("Market summary is not a ZIP file – the download format may have changed") from exc
    text_ = zf.read(zf.namelist()[0]).decode("utf-8", "replace")
    out = []
    for line in text_.splitlines():
        f = line.split("|")
        if len(f) < 10 or not f[1].strip():
            continue
        close = _num_or_none(f[7])
        if close is None:
            continue
        out.append({"symbol": f[1].strip().upper(), "open": _num_or_none(f[4]), "high": _num_or_none(f[5]),
                    "low": _num_or_none(f[6]), "close": close, "volume": _num_or_none(f[8]), "ldcp": _num_or_none(f[9])})
    return out


# --- HTTP client ---------------------------------------------------------------
class PSXClient:
    """Thin requests wrapper with retries, timeout and a polite inter-request delay."""

    def __init__(self, delay: float = config.REQUEST_DELAY, timeout: int = config.HTTP_TIMEOUT):
        self.delay, self.timeout = delay, timeout
        self._last = 0.0
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": config.USER_AGENT, "Accept": "text/html"})
        retry = Retry(total=config.HTTP_RETRIES, backoff_factor=1.5,
                      status_forcelist=(500, 502, 503, 504), allowed_methods=("GET",))
        self.session.mount("https://", HTTPAdapter(max_retries=retry))

    def get_html(self, url: str) -> str:
        wait = self.delay - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        try:
            resp = self.session.get(url, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ScraperError(f"Network error fetching {url}: {exc}") from exc
        finally:
            self._last = time.monotonic()
        if resp.status_code != 200:
            raise ScraperError(f"HTTP {resp.status_code} for {url}")
        resp.encoding = resp.encoding or "utf-8"
        return resp.text

    def get_file(self, url: str) -> bytes | None:
        """Download a published file; ``None`` when there is no file (e.g. a market holiday)."""
        wait = self.delay - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        try:
            resp = self.session.get(url, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ScraperError(f"Network error fetching {url}: {exc}") from exc
        finally:
            self._last = time.monotonic()
        if resp.status_code == 404 or resp.content[:2] != b"PK":
            return None
        if resp.status_code != 200:
            raise ScraperError(f"HTTP {resp.status_code} for {url}")
        return resp.content

    def fetch_market_summary(self, day) -> list[dict[str, Any]] | None:
        content = self.get_file(config.MARKET_SUMMARY_URL.format(day=day.isoformat()))
        return None if content is None else parse_market_summary(content)

    def fetch_allshr(self) -> list[dict[str, Any]]:
        return parse_allshr(self.get_html(config.ALLSHR_URL))

    def fetch_financial_announcements(self) -> list[dict[str, Any]]:
        return parse_financial_announcements(self.get_html(config.FIN_ANNOUNCEMENTS_URL))

    def fetch_company(self, symbol: str) -> dict[str, Any]:
        return parse_company_page(self.get_html(config.COMPANY_URL.format(symbol=symbol.upper())))
