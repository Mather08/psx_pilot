"""One-time copy of the SQLite database (data/psx.db) into Supabase / PostgreSQL.

    .venv\\Scripts\\python migrate_to_supabase.py            # uses DATABASE_URL from .env.local
    .venv\\Scripts\\python migrate_to_supabase.py --force    # also when Supabase already has prices

Creates the engine's tables in Supabase, copies every row, fixes the id counters, then locks the tables
(row level security) so the app's public key can read only the picks. Safe to re-run with --force: each
table is emptied and copied again.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

from sqlalchemy import create_engine, func, select, text

from pilot import ROOT, supa
from pilot import engine_bridge as eb
from run_daily import load_settings

log = logging.getLogger("migrate")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sqlite", default=str(ROOT / "data" / "psx.db"))
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    supa.load_local_env(ROOT / ".env.local")
    supa.normalize_db_url()
    if not os.getenv("DATABASE_URL", "").startswith("postgresql"):
        log.error("Set DATABASE_URL (postgresql://...) in .env.local first")
        return 1

    s = load_settings(ROOT / "pilot.env")
    e = eb.engine(s)                         # init_db: creates the tables in Supabase
    pg = e.db.get_engine()
    src = create_engine(f"sqlite:///{Path(a.sqlite).as_posix()}")
    PH = e.db.PriceHistory
    with pg.connect() as con:
        have = con.execute(select(func.count()).select_from(PH.__table__)).scalar_one()
    if have > 1000 and not a.force:
        log.error("Supabase already has %d price rows; pass --force to overwrite", have)
        return 1

    tables = e.db.Base.metadata.sorted_tables
    t0 = time.monotonic()
    with pg.begin() as dst:
        for t in reversed(tables):
            dst.execute(t.delete())
        for t in tables:
            with src.connect() as sc:
                rows = [dict(r._mapping) for r in sc.execute(select(t))]
            for i in range(0, len(rows), 5000):
                dst.execute(t.insert(), rows[i:i + 5000])
            if "id" in t.c and rows:
                dst.execute(text(f"select setval(pg_get_serial_sequence('{t.name}', 'id'), "
                                 f"(select max(id) from {t.name}))"))
            log.info("%-20s %7d rows", t.name, len(rows))
    supa.secure(pg)
    log.info("Done in %.0f s", time.monotonic() - t0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
