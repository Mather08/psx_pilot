"""Central configuration: URLs, HTTP behaviour, sector seeds and scoring defaults."""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)  # running from the PyInstaller executable
# Read-only bundled resources (seed CSV, built web UI) live next to the code, or inside the
# executable's unpack folder when frozen. Writable data must never go there.
BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
if os.getenv("PSX_DATA_DIR"):
    DATA_DIR = Path(os.environ["PSX_DATA_DIR"])
elif FROZEN:
    DATA_DIR = Path(os.getenv("LOCALAPPDATA", Path.home())) / "PSXAnalyzer"
else:
    DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
WEB_DIST = BASE_DIR / "web" / "dist"  # built React UI served by the API

# --- Database --------------------------------------------------------------
# SQLite by default; set DATABASE_URL for PostgreSQL, e.g.
#   postgresql+psycopg2://user:pass@localhost:5432/psx
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{(DATA_DIR / 'psx.db').as_posix()}")

# --- PSX Data Portal -------------------------------------------------------
PSX_BASE = "https://dps.psx.com.pk"
ALLSHR_URL = f"{PSX_BASE}/indices/ALLSHR"
COMPANY_URL = f"{PSX_BASE}/company/{{symbol}}"
# Public table of results announcements with declared dividends / bonus / rights and
# book-closure dates (roughly the last six months; history accumulates in the DB).
FIN_ANNOUNCEMENTS_URL = "https://www.psx.com.pk/psx/announcement/financial-announcements"
# Official daily download (Data Portal → Downloads → Market Summary (Closing)): a ZIP with one
# line per symbol: date|symbol|sector code|name|open|high|low|close|volume|previous close.
MARKET_SUMMARY_URL = f"{PSX_BASE}/download/mkt_summary/{{day}}.Z"

HTTP_TIMEOUT = 30            # seconds per request
HTTP_RETRIES = 3             # retries on 5xx / connection errors
REQUEST_DELAY = float(os.getenv("PSX_REQUEST_DELAY", "1.0"))  # polite gap between requests
USER_AGENT = "Mozilla/5.0 (compatible; PSXSectorAnalyzer/1.0; personal research)"

# --- Sector seeds ----------------------------------------------------------
# Labels match the sector text shown on dps.psx.com.pk company pages, so the
# ETL can overwrite them with the authoritative value it scrapes. The seed only
# exists so the sector dropdown is useful before the first sector discovery run.
SECTOR_SEED: dict[str, list[str]] = {
    "CEMENT": [
        "LUCK", "DGKC", "MLCF", "FCCL", "ACPL", "CHCC", "KOHC", "PIOC",
        "BWCL", "POWER", "FECTC", "GWLC", "THCCL", "DNCC", "FLYNG", "SMCPL",
    ],
    "FERTILIZER": ["EFERT", "FFC", "FATIMA", "AHCL", "ENGROH"],
    "COMMERCIAL BANKS": [
        "HBL", "UBL", "MCB", "MEBL", "BAHL", "BAFL", "ABL", "NBP", "AKBL",
        "FABL", "BOP", "JSBL", "BIPL",
    ],
    "OIL & GAS EXPLORATION COMPANIES": ["OGDC", "PPL", "MARI", "POL"],
    "OIL & GAS MARKETING COMPANIES": ["PSO", "APL", "SNGP", "SSGC"],
    "REFINERY": ["ATRL", "NRL", "PRL", "CNERGY"],
    "POWER GENERATION & DISTRIBUTION": ["HUBC", "KAPCO", "NCPL", "KEL"],
    "TECHNOLOGY & COMMUNICATION": ["SYS", "TRG", "NETSOL", "AIRLINK", "AVN"],
}
DEFAULT_SECTOR = "CEMENT"

# Bundled snapshot of every ALLSHR symbol with its PSX sector (symbol,name,sector,shares_m).
# Loaded into the database on startup so the dropdowns work without any crawling;
# regenerate with `python etl.py --discover --all --export-seed`.
SYMBOLS_SEED_CSV = BASE_DIR / "symbols_seed.csv"

# --- Scoring defaults (weights are re-normalised, so they need not sum to 1) --
DEFAULT_WEIGHTS = {
    "Valuation": 0.30,
    "Profitability": 0.25,
    "Growth": 0.15,
    "Financial Health": 0.15,
    "Dividend": 0.15,
}
MARGIN_OF_SAFETY = 0.10      # entry price discount below estimated fair value

# Pakistani listed companies mostly follow a July–June fiscal year. These are the
# usual reporting windows (month numbers) used for timeline hints.
RESULT_WINDOWS = {
    "Q1 results": (10, "late October"),
    "Half-year results (interim dividend)": (2, "February"),
    "Q3 results": (4, "late April"),
    "Annual results (final dividend)": (8, "August–September"),
}

# Virtual industries carved out of a PSX sector by company name (PSX has no 'Steel' sector;
# steel makers sit under ENGINEERING).
INDUSTRY_GROUPS = {
    "STEEL": {"sector": "ENGINEERING", "pattern": r"steel|iron"},
}
# Names of non-ordinary instruments (preference / convertible issues) excluded from planning.
NON_ORDINARY_PATTERN = r"\bpref\b|\bconvt\b|convertible|\(c\)|\bright\b"
# Status tags PSX appends to names of companies with listing problems.
PROBLEM_STATUS_PATTERN = r"non-compliant|suspended|defaulter"

# Announcement names that can't be matched to a symbol automatically (renames, odd spellings).
COMPANY_NAME_ALIASES = {
    "Shell Pakistan Limited": "WAFI",          # renamed Wafi Energy Pakistan
    "Mughal Iron (C)": "MUGHALC",
}

LOG_LEVEL =os.getenv("LOG_LEVEL", "INFO")
LOG_FILE = DATA_DIR / "psx_app.log"


def setup_logging() -> None:
    """Configure root logging once (console + rotating-free file log)."""
    root = logging.getLogger()
    if getattr(root, "_psx_configured", False):
        return
    import sys
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    root.setLevel(LOG_LEVEL)
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
    for handler in (logging.StreamHandler(), logging.FileHandler(LOG_FILE, encoding="utf-8")):
        handler.setFormatter(fmt)
        root.addHandler(handler)
    root._psx_configured = True  # type: ignore[attr-defined]
