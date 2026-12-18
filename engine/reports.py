"""Balance-sheet extraction from company report PDFs linked in PSX announcements.

PSX announcements ("Transmission of Quarterly/Annual Report …") link to the full report PDF at
``dps.psx.com.pk/download/document/<id>.pdf``. Text-based PDFs are parsed with pdfplumber:
the first *Statement of Financial Position* page is located and its line items are read to get
total equity, total liabilities, total assets, interest-bearing debt and cash.

Scanned (image-only) reports have no extractable text; they are recorded as ``scanned`` so the
user can enter those figures manually (or OCR can be added later).
"""
from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path

import config

log = logging.getLogger(__name__)

REPORT_TITLE = re.compile(
    r"transmission of .*(report|financial statement|accounts)|quarterly report|annual report|"
    r"half[- ]yearly report|condensed interim financial", re.I)
_AMOUNT = re.compile(r"\(?-?\d{1,3}(?:,\d{3})+(?:\.\d+)?\)?|\(?-?\d+\.\d+\)?")
_MONTHS = "january|february|march|april|may|june|july|august|september|october|november|december"
_AS_AT = re.compile(rf"as\s+at\s+({_MONTHS}|sep\.?|sept\.?)\s*(\d{{1,2}}),?\s*(\d{{4}})", re.I)
_AS_AT_DMY = re.compile(rf"as\s+at\s+(\d{{1,2}})\s+({_MONTHS}),?\s*(\d{{4}})", re.I)
DEBT_LINE = re.compile(r"borrowing|loan|financ(e|es|ing)\b|sukuk|\btfcs?\b|musharak|lease liabilit|"
                       r"term finance|debentures?|redeemable capital|"
                       r"current (portion|maturity) of (non[- ]current|long[- ]term) liabilit", re.I)
NOT_DEBT = re.compile(r"mark-?up|interest|accrued|profit|cost|receivable|deposit|advance|"
                      r"deferred income|grant|payable", re.I)
CASH_LINE = re.compile(r"^cash and (bank|cash equivalents)|^cash and bank balances|^bank balances", re.I)
MAX_PDF_BYTES = 40 * 1024 * 1024


@dataclass
class BalanceSheet:
    period_end: date | None
    total_equity: float | None       # PKR '000
    total_liabilities: float | None
    total_assets: float | None
    total_debt: float | None
    cash: float | None
    scope: str                       # unconsolidated / consolidated
    page: int
    status: str                      # parsed / check / no_balance_sheet / scanned
    note: str = ""
    method: str = "text"             # text (pdfplumber) / ocr

    def as_dict(self) -> dict:
        return asdict(self)


def is_report_title(title: str) -> bool:
    return bool(REPORT_TITLE.search(title or ""))


def _amount(tok: str) -> float:
    if tok in {"-", "–", "—"}:
        return 0.0
    neg = tok.startswith("(") or tok.startswith("-")
    v = float(tok.strip("()-").replace(",", ""))
    return -v if neg else v


def _value_tokens(line: str) -> tuple[str, list[str]]:
    """Split a statement line into (label, trailing value tokens).

    Reads tokens from the right while they are amounts or a lone dash (= nil), so
    'Short term borrowings - secured - 2,498,597' gives values ['-', '2,498,597'] (current
    period nil) and note numbers like the '6' in '… secured 6 72,652,441 76,246,486' stop the scan.
    """
    toks = line.split()
    vals: list[str] = []
    while toks and (_AMOUNT.fullmatch(toks[-1]) or toks[-1] in {"-", "–", "—"}):
        vals.insert(0, toks.pop())
        if len(vals) == 2:
            break
    if vals and all(v in {"-", "–", "—"} for v in vals) and len(vals) < 2:
        return line, []  # a dash that is part of the label, not a value
    return " ".join(toks), vals


def _unit_multiplier(text: str) -> float:
    """Convert to PKR '000 (the app's unit for balance-sheet figures)."""
    t = text.lower()
    if re.search(r"rupees?\s*in\s*million|rs\.?\s*in\s*million|\(rs\.?\s*m\)|pkr\s*million", t):
        return 1000.0
    if re.search(r"rupees?\s*[’'`]?\s*000|rupees?\s*in\s*thousand|rs\.?\s*[’'`]?\s*000|"
                 r"\(rs\.?\s*in\s*'?000\)|rupees in '000|rs in '000", t):
        return 1.0
    if re.search(r"\(\s*rupees\s*\)|amount in rupees|\(rs\.?\)", t):
        return 0.001
    head = t[:900]
    if re.search(r"\b(rupees|rs\.?|pkr)\b", head) and not re.search(r"000|thousand|million", head):
        return 0.001  # column header says plain 'Rupees' with no thousands/millions marker
    return 1.0  # PSX companies almost always report in thousands


def _period_end(text: str) -> date | None:
    for rx, order in ((_AS_AT, "mdy"), (_AS_AT_DMY, "dmy")):
        m = rx.search(text)
        if m:
            if order == "mdy":
                mon, day, yr = m.group(1), m.group(2), m.group(3)
            else:
                day, mon, yr = m.group(1), m.group(2), m.group(3)
            mon = mon.lower().rstrip(".")
            mon = {"sep": "september", "sept": "september"}.get(mon, mon)
            try:
                return datetime.strptime(f"{mon} {day} {yr}", "%B %d %Y").date()
            except ValueError:
                continue
    # Fallback: first column header, e.g. 'September 30, June 30,\n2026 2026'
    head = text[:800]
    m = re.search(rf"({_MONTHS})\s+(\d{{1,2}}),?", head, re.I)
    if m:
        y = re.search(r"\b(20\d{2})\b", head[m.end():])
        if y:
            try:
                return datetime.strptime(f"{m.group(1)} {m.group(2)} {y.group(1)}", "%B %d %Y").date()
            except ValueError:
                pass
    return None


def _is_balance_sheet_page(text: str) -> bool:
    t = text.lower()
    if not re.search(r"statement of financial position|balance sheet", t):
        return False
    if re.search(r"\.{5,}|contents", t) and len(_AMOUNT.findall(text)) < 15:
        return False  # table of contents
    return bool(re.search(r"total (equity and )?liabilities|equity and liabilities", t)) and \
        len(_AMOUNT.findall(text)) >= 15


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text.lower())


def parse_balance_sheet_text(text: str, page_no: int = 0) -> BalanceSheet:
    """Parse one statement-of-financial-position page (pure function, unit-testable).

    Works on pdfplumber text and on OCR text (where headings may lose their spaces, e.g.
    'TOTALEQUITYANDLIABILITIES'), so labels and headings are compared with spaces removed.
    """
    mult = _unit_multiplier(text)
    scope = "consolidated" if re.search(r"(?<!un)consolidated", _squash(text[:600])) else "unconsolidated"
    section, debt, cash, equity_subtotal = None, 0.0, None, None
    labelled: dict[str, float] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        label, nums = _value_tokens(line)
        if nums and not any(_AMOUNT.fullmatch(n) for n in nums):
            nums = []  # only dashes, e.g. a heading like 'Revenue reserves -'
        label = re.sub(r"\s+\d{1,2}(\.\d)?$", "", label).strip()  # drop trailing note number
        low = label.lower()
        if not nums:
            up = _squash(line).upper()
            if up.startswith("TOTAL"):
                continue
            if "CAPITALANDRESERVES" in up or ("EQUITY" in up and "LIABILITIES" not in up):
                section = "equity"
            elif "LIABILITIES" in up:
                section = "liab"
            elif "ASSETS" in up and "NETASSETS" not in up:
                section = "assets"
            continue
        current = _amount(nums[-2] if len(nums) >= 2 else nums[-1]) * mult
        if low:
            labelled.setdefault(_squash(low), current)
        elif section == "equity":
            equity_subtotal = current  # last unlabelled subtotal of the equity block
        if section == "liab" and DEBT_LINE.search(low) and not NOT_DEBT.search(low):
            debt += current
        if section == "assets" and cash is None and CASH_LINE.search(low):
            cash = current

    def find(*patterns: str) -> float | None:
        for p in patterns:
            rx = p.replace(" ", "")
            for k, v in labelled.items():
                if re.fullmatch(rx, k):
                    return v
        return None

    tel = find(r"total equity and liabilities", r"total liabilities and equity",
               r"total equity & liabilities")
    tl = find(r"total liabilities")
    ta = find(r"total assets") or tel
    te = find(r"total equity", r"total shareholders'? equity", r"shareholders'? equity",
              r"total equity attributable to.*", r"net assets")
    if te is None and tel is not None and tl is not None:
        te = tel - tl
    if te is None and equity_subtotal is not None:
        te = equity_subtotal
    if te is None and ta is not None and tl is not None:
        te = ta - tl
    if tl is None and tel is not None and te is not None:
        tl = tel - te

    status, note = "parsed", ""
    if te is None or te <= 0:
        status, note = "check", "Could not determine total equity"
    elif ta and tl is not None and abs(ta - (te + tl)) / ta > 0.02:
        status, note = "check", "Assets ≠ equity + liabilities (parse may be off)"
    return BalanceSheet(_period_end(text), te, tl, ta, debt if debt else 0.0, cash, scope,
                        page_no, status, note)


# --- OCR for scanned reports ---------------------------------------------------------------
_OCR_ENGINE = None


def ocr_available() -> bool:
    from importlib.util import find_spec

    return all(find_spec(m) is not None for m in ("pypdfium2", "rapidocr_onnxruntime"))


def _ocr_engine():
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR
        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def normalize_ocr_line(line: str) -> str:
    """Repair common OCR damage in numbers: '1,822, 195' -> '1,822,195',
    '325,892583' -> '325,892,583', '35.297.383' -> '35,297,383'."""
    line = re.sub(r"(\d),\s+(\d{3})\b", r"\1,\2", line)
    line = re.sub(r"\b(\d{1,3})\.(\d{3})\.(\d{3})\b", r"\1,\2,\3", line)

    def fix(m: re.Match) -> str:
        tok = m.group(0)
        groups = tok.split(",")
        if all(len(g) == 3 for g in groups[1:]):
            return tok
        digits = tok.replace(",", "")
        return f"{int(digits):,}" if len(digits) >= 4 else tok

    return re.sub(r"\d{1,3}(?:,\d+)+", fix, line)


def ocr_page_text(image) -> str:
    """OCR an image and rebuild reading-order lines by grouping boxes on the same row."""
    import numpy as np

    res, _ = _ocr_engine()(np.array(image.convert("RGB")))
    items = []
    for box, txt, _conf in res or []:
        ys, xs = [pt[1] for pt in box], [pt[0] for pt in box]
        items.append(((min(ys) + max(ys)) / 2, min(xs), max(ys) - min(ys), txt))
    items.sort()
    rows: list[list] = []
    for y, x, h, t in items:
        if rows and abs(rows[-1][0] - y) < max(h, 10) * 0.6:
            rows[-1][1].append((x, t))
        else:
            rows.append([y, [(x, t)]])
    return "\n".join(normalize_ocr_line(" ".join(t for _, t in sorted(parts))) for _, parts in rows)


def ocr_balance_sheet(pdf_path: Path, prefer: str = "unconsolidated", max_pages: int = 150,
                      max_full_parses: int = 3) -> BalanceSheet:
    """Find the statement of financial position in a scanned PDF by OCR-ing page headers,
    then OCR that page in full and parse it."""
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        preferred, others = [], []
        for i in range(min(len(pdf), max_pages)):
            img = pdf[i].render(scale=1.0).to_pil()
            w, h = img.size
            head = _squash(ocr_page_text(img.crop((0, 0, w, int(h * 0.25)))))
            if "financialposition" in head or "balancesheet" in head:
                consolidated = bool(re.search(r"(?<!un)consolidated", head))
                if consolidated == (prefer == "consolidated"):
                    preferred.append(i)
                    break
                others.append(i)
        best = None
        for idx in (preferred + others)[:max_full_parses]:
            text = ocr_page_text(pdf[idx].render(scale=2.5).to_pil())
            bs = parse_balance_sheet_text(text, idx + 1)
            if bs.cash is None and idx + 1 < len(pdf):
                bs.cash = parse_balance_sheet_text(
                    ocr_page_text(pdf[idx + 1].render(scale=2.5).to_pil()), idx + 2).cash
            if best is None or (bs.status == "parsed" and best.status != "parsed"):
                best = bs
            if bs.status == "parsed":
                break
    finally:
        pdf.close()
    if best is None:
        return BalanceSheet(None, None, None, None, None, None, "", 0, "scanned",
                            "Scanned PDF – OCR found no statement of financial position", "ocr")
    best.method = "ocr"
    best.note = ("Read by OCR – please spot-check. " + best.note).strip()
    return best


def extract_balance_sheet(pdf_path: Path, prefer: str = "unconsolidated") -> BalanceSheet:
    import pdfplumber

    with pdfplumber.open(pdf_path) as pdf:
        texts = [(i + 1, p.extract_text() or "") for i, p in enumerate(pdf.pages)]
    if sum(len(t) for _, t in texts) < 200 * max(1, len(texts) // 4):
        return _scanned(pdf_path, prefer, "Scanned (image-only) PDF – enter figures manually")
    candidates = [(n, t) for n, t in texts if _is_balance_sheet_page(t)]
    if not candidates:
        text_pages = sum(1 for _, t in texts if len(t) > 200)
        if text_pages < len(texts) * 0.5:
            return _scanned(pdf_path, prefer,
                            "Financial statements are scanned images – enter figures manually")
        return BalanceSheet(None, None, None, None, None, None, "", 0, "no_balance_sheet",
                            "No statement of financial position found in the text")
    parsed = [parse_balance_sheet_text(t, n) for n, t in candidates]
    best = sorted(parsed, key=lambda b: (b.status != "parsed", b.scope != prefer, b.page))[0]
    if best.cash is None and best.page < len(texts):  # assets may continue on the next page
        nxt = parse_balance_sheet_text(texts[best.page][1], best.page + 1)
        best.cash = nxt.cash
    return best


def extract_to_dict(pdf_path: str, prefer: str = "unconsolidated") -> dict:
    """Picklable entry point for the parser worker process (see ``etl._parse_report``)."""
    return extract_balance_sheet(Path(pdf_path), prefer).as_dict()


def _scanned(pdf_path: Path, prefer: str, note: str) -> BalanceSheet:
    """Scanned PDF: use OCR when the OCR engine is installed, else report it as scanned."""
    if ocr_available():
        try:
            return ocr_balance_sheet(pdf_path, prefer)
        except Exception as exc:  # OCR must never break the ETL
            log.warning("OCR failed for %s: %s", pdf_path.name, exc)
            note = f"OCR failed ({type(exc).__name__}) – enter figures manually"
    return BalanceSheet(None, None, None, None, None, None, "", 0, "scanned", note)


def download_pdf(client, url: str, dest: Path) -> Path:
    """Download a report PDF through the polite PSX client (cached on disk)."""
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    resp = client.session.get(url, timeout=120, stream=True)
    resp.raise_for_status()
    size = 0
    with open(dest, "wb") as fh:
        for chunk in resp.iter_content(1 << 16):
            size += len(chunk)
            if size > MAX_PDF_BYTES:
                fh.close()
                dest.unlink(missing_ok=True)
                raise ValueError("PDF larger than 40 MB – skipped")
            fh.write(chunk)
    return dest


REPORTS_DIR = config.DATA_DIR / "reports"
