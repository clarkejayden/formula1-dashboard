#!/usr/bin/env python3
"""Fetch historical Monaco GP results (2023–2025) from OpenF1."""

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path

BASE = "https://api.openf1.org/v1"
ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "data" / "monaco_history.json"
REQUEST_DELAY = 0.35

MONACO_MEETINGS = [
    (2023, 1210),
    (2024, 1236),
    (2025, 1261),
]


def api_get(path, params=None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    time.sleep(REQUEST_DELAY)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:
                time.sleep(4 * (attempt + 1))
                continue
            raise


def best_quali_time(result):
    dur = result.get("duration")
    if dur is None:
        return None
    if isinstance(dur, list):
        valid = [x for x in dur if x is not None]
        return min(valid) if valid else None
    return float(dur)


def fetch_history():
    history = defaultdict(lambda: {"quali": [], "race": []})

    for year, meeting_key in MONACO_MEETINGS:
        sessions = api_get("/sessions", {"meeting_key": meeting_key})
        for sess in sessions:
            stype = sess.get("session_type")
            if stype not in ("Qualifying", "Race"):
                continue
            sk = sess["session_key"]
            results = api_get("/session_result", {"session_key": sk})
            drivers = api_get("/drivers", {"session_key": sk})
            dmap = {
                d["driver_number"]: {
                    "acronym": d.get("name_acronym"),
                    "full_name": d.get("full_name"),
                    "team": d.get("team_name"),
                }
                for d in drivers
            }

            if stype == "Qualifying":
                rows = []
                for r in results:
                    t = best_quali_time(r)
                    ac = dmap.get(r.get("driver_number"), {}).get("acronym")
                    pos = r.get("position")
                    if t and ac and pos:
                        rows.append((ac, pos, t))
                if not rows:
                    continue
                pole = min(t for _, _, t in rows)
                for ac, pos, t in rows:
                    history[ac]["quali"].append({
                        "year": year,
                        "position": pos,
                        "gap_to_pole": round(t - pole, 3),
                        "lap_time": round(t, 3),
                    })

            else:  # Race
                for r in results:
                    ac = dmap.get(r.get("driver_number"), {}).get("acronym")
                    pos = r.get("position")
                    if not ac or not pos:
                        continue
                    history[ac]["race"].append({
                        "year": year,
                        "position": pos,
                        "dnf": bool(r.get("dnf")),
                        "won": pos == 1,
                        "podium": pos <= 3,
                    })

    return {ac: dict(v) for ac, v in sorted(history.items())}


def main():
    print("Fetching Monaco history 2023–2025...", file=sys.stderr)
    drivers = fetch_history()
    payload = {
        "generated": datetime.utcnow().isoformat(),
        "years": [y for y, _ in MONACO_MEETINGS],
        "drivers": drivers,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_PATH, "w") as f:
        json.dump(payload, f, indent=2)
    print(f"Wrote {OUT_PATH} ({len(drivers)} drivers)", file=sys.stderr)


if __name__ == "__main__":
    main()
