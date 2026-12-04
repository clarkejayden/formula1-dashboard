# Formula 1 dashboard — 2026 season

Race predictions and win probabilities for every round of the 2026 calendar, plus a
Strategy & Sectors view for the Monaco Grand Prix.

## Run the dashboard

```bash
python3 gui/app.py
```

Opens http://127.0.0.1:8765. Options: `--port 9000`, `--no-browser`.

Viewing the cached season needs only the Python 3 standard library. The "Update from FastF1"
and "Sync all sessions" buttons download new sessions and need the `fastf1` package.

## Strategy & Sectors (Monaco)

Select the Monaco round, then the **Strategy & Sectors** tab. It shows:

- qualifying sector times: observed, predicted from practice alone, and the model's error;
- tyre degradation per compound and a team tyre-wear ranking;
- weather measured in each session;
- the fastest stint plans per team under five weather scenarios.

The data comes from [OpenF1](https://openf1.org). To refresh it, run in this order:

| Step | Command | Writes |
|---|---|---|
| 1 | `python3 scripts/fetch_and_analyze.py` | `data/analysis_raw.json` (last five GPs) |
| 2 | `python3 scripts/fetch_monaco_fp.py` | adds Monaco FP1–FP3 and qualifying to the same file |
| 3 | `python3 scripts/fetch_monaco_history.py` | `data/monaco_history.json` (2023–2025) |
| 4 | `python3 scripts/fetch_monaco_strategy.py` | `data/monaco_strategy_raw.json` (laps with tyres, weather) |
| 5 | `python3 scripts/predict_monaco.py` | `data/monaco_predictions.json` |
| 6 | `python3 scripts/build_insights.py` | `data/monaco_insights.json` |

The dashboard reruns step 6 by itself whenever its inputs are newer than its output.

Every assumed number in the strategy model is a named constant at the top of
`scripts/build_insights.py` and is listed under "Model assumptions" at the bottom of the tab.
Tyre degradation is low confidence: Monaco practice yields very few clean long runs, so the
rates lean on race stints from earlier 2026 rounds.

To add the tab for another event, add an entry to `INSIGHTS` in `gui/app.py` pointing at that
event's insights file.

## How it stays fast

The server computes the season predictions once and keeps them in memory until the season
file changes or "Refresh predictions" is pressed. The page arrives with the calendar and the
default round already inlined, and responses are gzip-compressed with ETags.
