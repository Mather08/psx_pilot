"""Can this machine reach the PSX pages the job needs? Prints one line per URL; exit 1 if a required one fails.

Run first in GitHub Actions: if PSX blocks GitHub's (US/EU cloud) addresses, the log says so in seconds
and you can switch to running the job on your PC (see README, "Plan B").
"""
import sys
from datetime import date, timedelta

import requests

UA = {"User-Agent": "Mozilla/5.0 (compatible; PSXSectorAnalyzer/1.0; personal research)"}
day = date.today()
while True:                                   # the most recent weekday before today
    day -= timedelta(days=1)
    if day.weekday() < 5:
        break
CHECKS = [
    ("company page", f"https://dps.psx.com.pk/company/OGDC", True),
    ("market summary", f"https://dps.psx.com.pk/download/mkt_summary/{day.isoformat()}.Z", False),
    ("dividends", "https://www.psx.com.pk/psx/announcement/financial-announcements", False),
]
failed = False
for name, url, required in CHECKS:
    try:
        r = requests.get(url, headers=UA, timeout=30)
        status = f"HTTP {r.status_code}, {len(r.content):,} bytes"
        ok = r.status_code == 200 or (name == "market summary" and r.status_code == 404)  # 404 = holiday
    except requests.RequestException as exc:
        status, ok = f"error: {exc}", False
    print(f"{'OK ' if ok else 'BAD'} {name:15} {status}  {url}")
    failed |= required and not ok
sys.exit(1 if failed else 0)
