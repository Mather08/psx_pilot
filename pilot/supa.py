"""Supabase (PostgreSQL) helpers: lock the engine's tables down and publish picks for the app.

The job connects as the database owner (DATABASE_URL), which is not affected by row level security.
The app uses Supabase's public "anon" key over the REST API, so every table gets row level security
switched on, and only the ``picks`` table gets a read-only policy. Nothing else is visible to the app.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from sqlalchemy import text

log = logging.getLogger(__name__)

PICKS_DDL = """
create table if not exists public.picks (
    data_date        date primary key,
    for_trading_day  date not null,
    generated_at     timestamptz not null,
    payload          jsonb not null
)"""


def load_local_env(path: Path) -> None:
    """KEY=VALUE lines from a git-ignored file (for runs on your PC). Real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def normalize_db_url() -> None:
    """Supabase shows postgres(ql)://...; use postgresql+psycopg2://... (the driver in requirements.txt)."""
    url = os.environ.get("DATABASE_URL", "").strip()
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):     # name the installed driver (SQLAlchemy 2.1 defaults to psycopg 3)
            url = "postgresql+psycopg2://" + url[len(prefix):]
    if url:
        os.environ["DATABASE_URL"] = url
        import sys
        cfg = sys.modules.get("config")          # the engine's config may already have read the old value
        if cfg is not None:
            cfg.DATABASE_URL = url


def is_postgres(engine) -> bool:
    return engine.dialect.name == "postgresql"


def secure(engine) -> None:
    """Create the picks table; RLS on for every table in the public schema; anon may only read picks."""
    if not is_postgres(engine):
        return
    with engine.begin() as con:
        con.execute(text(PICKS_DDL))
        tables = [r[0] for r in con.execute(text(
            "select tablename from pg_tables where schemaname = 'public'"))]
        for t in tables:
            con.execute(text(f'alter table public."{t}" enable row level security'))
        con.execute(text("""
            do $$ begin
              if not exists (select 1 from pg_policies
                             where schemaname = 'public' and tablename = 'picks' and policyname = 'app reads picks') then
                create policy "app reads picks" on public.picks for select to anon, authenticated using (true);
              end if;
            end $$"""))
        # belt and braces: the app's roles can read picks and nothing else
        con.execute(text("revoke all on all tables in schema public from anon, authenticated"))
        con.execute(text("grant select on public.picks to anon, authenticated"))
    log.info("Supabase: %d tables locked (row level security), picks readable by the app", len(tables))


def save_picks(engine, out: dict) -> None:
    """Upsert one day's picks (the same JSON the job writes to data/latest.json)."""
    if not is_postgres(engine):
        return
    with engine.begin() as con:
        con.execute(text("""
            insert into public.picks (data_date, for_trading_day, generated_at, payload)
            values (:d, :f, :g, cast(:p as jsonb))
            on conflict (data_date) do update
              set for_trading_day = excluded.for_trading_day,
                  generated_at    = excluded.generated_at,
                  payload         = excluded.payload"""),
            {"d": out["data_date"], "f": out["for_trading_day"], "g": out["generated_at"],
             "p": json.dumps(out, ensure_ascii=False)})
    log.info("Supabase: saved picks for %s (data %s)", out["for_trading_day"], out["data_date"])
