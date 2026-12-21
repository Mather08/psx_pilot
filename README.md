# PSX Picks pilot

Daily, rules-based next-day suggestions for Pakistan Stock Exchange stocks, built from the PSX Trader
engine. You read them on your phone and place any orders yourself in JS Invest Pro. **Nothing here places
orders.** This is a pilot. The suggestions are not investment advice.

```
GitHub Actions (weekdays, after the close)     Supabase (free Postgres)         Phone
  run_daily.py                                   all history, fundamentals,      PSX Picks app (Flutter)
    fetch PSX data -> score -> picks       <->   dividends; table "picks"   ->   budget + industries
                                                                                 -> list with quantities
```

GitHub only runs the job. Every day's data is saved in Supabase, so the history keeps growing the same
way it does in the bot's database on your PC, and nothing is committed to the repo.

## What's in the folder

| Path | What |
|---|---|
| `run_daily.py` | The daily job: fetch, analyse, write `data/latest.json` (plus `data/archive/<date>.json`) |
| `pilot.env` | Settings: sectors, stop/target rules, costs (same keys as the bot's `.env`) |
| `pilot/` | Copied unchanged from `psx_trader/trader`: `engine_bridge.py`, `daymodel.py`, `strategy.py`, `technicals.py`, `models.py`, `settings.py` |
| `engine/` | Copy of `psx_trader/engine`: the PSX Analyzer engine (scraping, ratings, fair value) |
| `probe_psx.py` | Quick check that PSX's pages are reachable from the machine it runs on |
| `pilot/supa.py` | Supabase: locks the tables (row level security), saves each day's picks in table `picks` |
| `migrate_to_supabase.py` | One-time copy of a SQLite database (`data/psx.db`) into Supabase |
| `seed/psx.db.gz` | Starting database: about 290 days of prices and fundamentals, public PSX data only |
| `.github/workflows/daily.yml` | The scheduled GitHub Action |
| *(app)* | The Flutter app lives outside this repo, in `C:\Users\mathe\StudioProjects\psx_picks` |

The live bot folder `psx_trader` is not used or changed by any of this.

## What the JSON holds

`data/latest.json` lists the stocks that have something to do the next trading day, grouped by sector.
Each stock has `symbol`, `name`, `sector`, `last_close`, `data_date`, `rating` (Buy/Hold/Watch),
`score`, `fair_value`, plus one or both of these:

* **`swing`** (hold 2–10 days) uses the bot's swing rule: an engine rating of Buy or Hold plus an
  uptrend with a pullback to the 20-day average or a breakout. It gives:
  * `entry_limit`: the last close + 0.5%. `entry_low` is half a normal day's move below the close.
  * `target`: `TAKE_PROFIT` above the limit (6% by default).
  * `stop_loss`: the larger of `STOP_LOSS_PCT` (7%) and 2× daily volatility.
  * `expected_move_pct`, `net_after_costs_pct`, and a one-line `reason`.
* **`day`** (buy at the open, sell before the close) comes from the gap-reversal model
  (`daymodel.py`), turned into a rule you can place by hand:
  *"Buy at the open only if it opens at or below Rs P."* P is the highest open price at which the model
  still expects **0.4% before costs**, assuming the market as a whole opens flat. If the market opens
  up, the model's expectation is higher. There's no fixed target: sell before the close, with a 2% stop.
  If several stocks meet their rule, take the one that opened furthest below its limit.
  The model's recent out-of-sample record is in `day_rule.model`. If its last 15 or more picks lost
  money on average, `paused` is true and no day rules are written.

Costs are 0.25% per side, 0.5% round trip. They're in `cost_pct_per_side` and the app includes them.

What the study found: the top pick bought at the open and held to the close averaged about +0.9% per
trade after costs. Paying 0.5% above the open cut that to about +0.5%. The edge weakened in Nov/Dec 2026.
At exactly the limit price the model expects only +0.4% − 0.5% costs = −0.1%. The edge comes from opens
well below the limit, so never chase above it.

## Run the job on your PC

```powershell
cd C:\Users\mathe\Documents\2020\psx_pilot
py -3.14 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python run_daily.py
```

* Run it after **16:30 Pakistan time**. While PSX is trading, the job refuses to fetch, because company
  pages then show intraday prices. Use `--allow-intraday` to override.
* `--no-fetch` analyses the stored data without downloading anything (a few seconds).
* A full fetch takes about 5–8 minutes: 214 company pages at one per second, plus the day's Market Summary.
* Without `DATABASE_URL` the job uses the local SQLite file `data/psx.db`. To use Supabase from your PC, put
  `DATABASE_URL=postgresql://...` (the same connection string as the GitHub secret) in a file named
  `.env.local` here. It is git-ignored.
* On a new machine without Supabase, the first run starts from `seed/psx.db.gz`:
  `.venv\Scripts\python -c "import gzip,shutil;shutil.copyfileobj(gzip.open('seed/psx.db.gz'),open('data/psx.db','wb'))"`

## Set up Supabase (free, once)

1. In the Supabase dashboard create a project (any name; region **East US**, close to GitHub's runners).
   Keep the database password.
2. **Connect** (top of the project page) → **Session pooler** → copy the URI. Replace `[YOUR-PASSWORD]`
   with the database password. That string is `DATABASE_URL`; it is a secret.
3. On GitHub: repo **Settings → Secrets and variables → Actions**:
   * **Secrets** tab → New repository secret `DATABASE_URL` = the string from step 2.
   * **Variables** tab → `SUPABASE_URL` = the Project URL (`https://xxxx.supabase.co`) and
     `SUPABASE_ANON_KEY` = the anon / publishable key (Project Settings → API Keys). These are public.
4. Copy the existing data in once, from your PC (with `DATABASE_URL` in `.env.local`):
   `.venv\Scripts\python migrate_to_supabase.py`
5. In the app's ⚙ Data source screen, enter the Project URL and the anon / publishable key.

Security: every run switches on row level security for all tables and lets the public key read only the
`picks` table. The secret (service_role) key is not used anywhere. The `DATABASE_URL` secret stays in GitHub
and in your `.env.local`.

The free plan pauses a project after 7 days without activity. The job runs every weekday and a Sunday check
also touches it, so that shouldn't happen; if it ever does, click **Restore** in the dashboard.

## Run with GitHub Actions (free)

The code is in the private repo https://github.com/Mather08/psx_pilot (branch `main`).

1. Open **Actions → Daily PSX picks → Run workflow** once after 16:30 PKT.
2. The **"Can GitHub reach PSX?"** step shows whether PSX answers GitHub's servers.
3. After that it runs by itself every weekday. GitHub's schedule is best-effort (on 18 Dec the 16:45 run
   started at 21:56), so it tries at 16:45, 17:50, 19:20 and 21:10 PKT and at 06:30 PKT the next morning.
   Once Supabase has the day's picks, later tries stop after a ~10 s check.
   A manual run during trading hours ends green with a "Picks not updated" note and changes nothing.
4. Each run also keeps `latest.json` as a downloadable artifact for 14 days.

**Cost:** a private repo on the Free plan gets 2,000 Actions minutes a month; this job uses about
250–300. Without a card on file GitHub stops jobs at the limit; it doesn't charge. Supabase's free plan
(about 500 MB of database) holds many years of this data (about 20 MB now, 5–10 MB more a year).

**Older option: the app reading a GitHub file.** The ⚙ Data source screen still has "Other source: a GitHub
file", used only when the Supabase fields are empty. It needs a fine-grained token with Contents read-only
access to the repo. The job no longer commits `data/latest.json`, so this only shows the last committed copy.

## Plan B: run on your PC and push the JSON

If GitHub can't reach PSX, run the job on your PC with Windows Task Scheduler at 16:45 on weekdays and
save to Supabase from there (`DATABASE_URL` in `.env.local`). Create a `publish.ps1`:

```powershell
cd C:\Users\mathe\Documents\2020\psx_pilot
.venv\Scripts\python run_daily.py
```

Then register it once (Task Scheduler GUI, or this one-liner):

```powershell
schtasks /Create /TN "PSX Picks" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 16:45 /TR "powershell -ExecutionPolicy Bypass -File C:\Users\mathe\Documents\2020\psx_pilot\publish.ps1"
```

With Plan B the PC only needs to be on at about 16:45, not all day. Remove the `schedule:` block from
`daily.yml` so GitHub doesn't also try to run the job.

## The app

```powershell
cd C:\Users\mathe\StudioProjects\psx_picks
flutter test
flutter run                      # phone over USB, or: flutter run -d chrome
flutter build apk --release      # or add --split-per-abi for a smaller APK (use the arm64-v8a one)
```

The APK ends up in `psx_picks\build\app\outputs\flutter-apk\app-release.apk`. Copy it to the phone and install it.
It's signed with the debug key, which is fine for your own phone.

* **Pointing the app at Supabase:** enter the Project URL and the anon / publishable key in the ⚙ Data source
  screen, or build them in: `--dart-define=SUPABASE_URL=https://xxxx.supabase.co --dart-define=SUPABASE_KEY=…`.
  **Test connection** checks them (and refuses a secret key). Android 6.0 or newer is needed.
* With no Supabase settings and the GitHub URL cleared, the app shows the bundled sample (`psx_picks\assets\sample_latest.json`). To refresh the
  sample, copy `data/latest.json` over it and rebuild.
* The last downloaded copy is saved, so the app still shows it offline.
* Choose Swing or Day, choose industries (none chosen means all), enter a budget, and set the maximum number of stocks.
  The budget is split evenly across the stocks shown, and each card shows the share quantity
  including 0.25% costs, along with the entry limit, target, stop-loss, reason and data date.

## Changing the rules

Edit `pilot.env`. It uses the same keys as the bot's `.env`: `SECTORS`, `STOP_LOSS_PCT`, `TAKE_PROFIT` (a
percentage or `fair_value`), `DAY_MODEL_MIN_EDGE`, `COST_PCT_PER_SIDE`, and so on. The app lists whatever
sectors the job scored.
