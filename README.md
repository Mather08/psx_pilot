# PSX Picks pilot

Daily, rules-based next-day suggestions for Pakistan Stock Exchange stocks, built from the PSX Trader
engine. You read them on your phone and place any orders yourself in JS Invest Pro. **Nothing here places
orders.** This is a pilot. The suggestions are not investment advice.

```
GitHub Actions (weekdays, after the close)        Phone
  run_daily.py                                    PSX Picks app (Flutter)
    fetch PSX data -> score -> data/latest.json  ->  pick industries + budget -> list with quantities
    commit latest.json to the repo                   (reads raw.githubusercontent.com)
```

## What's in the folder

| Path | What |
|---|---|
| `run_daily.py` | The daily job: fetch, analyse, write `data/latest.json` (plus `data/archive/<date>.json`) |
| `pilot.env` | Settings: sectors, stop/target rules, costs (same keys as the bot's `.env`) |
| `pilot/` | Copied unchanged from `psx_trader/trader`: `engine_bridge.py`, `daymodel.py`, `strategy.py`, `technicals.py`, `models.py`, `settings.py` |
| `engine/` | Copy of `psx_trader/engine`: the PSX Analyzer engine (scraping, ratings, fair value) |
| `probe_psx.py` | Quick check that PSX's pages are reachable from the machine it runs on |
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
* On a new machine, the first run starts from `seed/psx.db.gz`:
  `.venv\Scripts\python -c "import gzip,shutil;shutil.copyfileobj(gzip.open('seed/psx.db.gz'),open('data/psx.db','wb'))"`

## Publish with GitHub Actions (free)

The code is in the private repo https://github.com/Mather08/psx_pilot (branch `main`).

1. On the repo's **Actions** tab, enable workflows if asked. Then open **Daily PSX picks → Run workflow**
   once after 16:30 PKT.
2. Check the **"Can GitHub reach PSX?"** step in the run log. If it shows `BAD … HTTP 403` or a
   timeout, PSX is blocking GitHub's cloud addresses. In that case, use Plan B.
3. When it works, the job commits `data/latest.json` every weekday after the close. GitHub's schedule is
   best-effort (on 18 Dec the 16:45 run started at 21:56), so it tries at 16:45, 17:50, 19:20 and 21:10 PKT,
   and at 06:30 PKT the next morning. Once the day is published, later tries stop after a ~15 s check.
   A manual run during trading hours ends green with a "Picks not updated" note and changes nothing.
   The database is kept in the Actions cache between runs, not in git.

**Cost:** a private repo on the Free plan gets 2,000 Actions minutes a month. This job uses about 8–10
minutes for the run that publishes, plus a few short checks; 22 days ≈ 250–300 min/month. Without a card on file, GitHub stops jobs at
the limit; it doesn't charge. (A public repo would have unlimited minutes, and the app would need no token.)
GitHub Pages isn't used.

**The app reads the private repo with a token.** Create one on github.com:
Settings → Developer settings → Personal access tokens → **Fine-grained tokens** → Generate new token.
Repository access: **Only select repositories → psx_pilot**. Permissions: **Contents → Read-only**.
Pick an expiry date (for example 1 year) and copy the token (`github_pat_…`). Paste it into the app's
⚙ Data source screen. It's kept in Android's encrypted storage and sent only to api.github.com. With a token,
the app reads the file through the GitHub API
(`https://api.github.com/repos/Mather08/psx_pilot/contents/data/latest.json?ref=main`). When the token
expires, the app says "HTTP 401" and keeps showing the last saved picks until you paste a new one.

## Plan B: run on your PC and push the JSON

If GitHub can't reach PSX, run the job on your PC with Windows Task Scheduler at 16:45 on weekdays and
push only the JSON. Create a `publish.ps1`:

```powershell
cd C:\Users\mathe\Documents\2020\psx_pilot
.venv\Scripts\python run_daily.py
git add data/latest.json data/archive
git commit -m "picks" ; git push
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

* **Pointing the app at the published JSON:** the app already points at
  `https://raw.githubusercontent.com/Mather08/psx_pilot/main/data/latest.json`. Add the token (above) in the
  ⚙ Data source screen. To use a different URL, change it there, or build with `--dart-define=PICKS_URL=…`.
  Android 6.0 or newer is needed (for the encrypted token storage).
* With the URL cleared, the app shows the bundled sample (`psx_picks\assets\sample_latest.json`). To refresh the
  sample, copy `data/latest.json` over it and rebuild.
* The last downloaded copy is saved, so the app still shows it offline.
* Choose Swing or Day, choose industries (none chosen means all), enter a budget, and set the maximum number of stocks.
  The budget is split evenly across the stocks shown, and each card shows the share quantity
  including 0.25% costs, along with the entry limit, target, stop-loss, reason and data date.

## Changing the rules

Edit `pilot.env`. It uses the same keys as the bot's `.env`: `SECTORS`, `STOP_LOSS_PCT`, `TAKE_PROFIT` (a
percentage or `fair_value`), `DAY_MODEL_MIN_EDGE`, `COST_PCT_PER_SIDE`, and so on. The app lists whatever
sectors the job scored.
