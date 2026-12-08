# Formula 1 dashboard — 2026 season

Race predictions and win probabilities for every round of the 2026 calendar, plus a
Strategy & Sectors view for every round that has been run.

## Run the dashboard

```bash
python3 gui/app.py
```

Opens http://127.0.0.1:8765. Options: `--port 9000`, `--no-browser`.

Viewing the cached season needs only the Python 3 standard library. The "Update from FastF1"
and "Sync all sessions" buttons download new sessions and need the `fastf1` package.

## Strategy & Sectors

Select any round that has started, then the **Strategy & Sectors** tab. It shows:

- qualifying sector times: observed, predicted from the sessions before qualifying, and the
  model's error (a wet qualifying is shown but not scored against the dry-track forecast);
- tyre degradation per compound and a team tyre-wear ranking;
- weather measured in each session;
- the fastest stint plans per team under five weather scenarios.

Each round is modelled only from what was known before its race: that weekend's practice and
qualifying, plus the races of the six rounds before it.

The data comes from [OpenF1](https://openf1.org):

| Command | What it does |
|---|---|
| `python3 scripts/fetch_strategy.py` | downloads rounds that are new or were incomplete, then rebuilds their insights |
| `python3 scripts/fetch_strategy.py --round 6 7` | re-downloads specific rounds |
| `python3 scripts/fetch_strategy.py --all` | re-downloads the whole season |
| `python3 scripts/build_insights.py` | rebuilds every round's insights from the downloaded data (no network) |
| `python3 scripts/build_insights.py --round 6` | rebuilds one round |

Downloads go to `data/strategy/raw/round_NN.json` and the tab reads
`data/strategy/insights/round_NN.json`. Run `fetch_strategy.py` after each session of a race
weekend to bring the current round up to date; restart the dashboard (or press "Refresh
predictions") for a newly added round to get its tab.

Every assumed number in the strategy model is a named constant at the top of
`scripts/build_insights.py` (including the per-circuit lap counts and pit-lane losses in
`CIRCUITS`) and is listed under "Model assumptions" at the bottom of the tab. Tyre
degradation is the least certain part: practice long runs are few and noisy, so the rates
are blended with race stints from earlier rounds and each compound carries a confidence badge.

## How it stays fast

The server computes the season predictions once and keeps them in memory until the season
file changes or "Refresh predictions" is pressed. The page arrives with the calendar and the
default round already inlined, and responses are gzip-compressed with ETags.
