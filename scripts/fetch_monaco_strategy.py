#!/usr/bin/env python3
"""Fetch tyre-stint, lap and weather data for the Strategy & Sectors tab.

Pulls from OpenF1:
  * Monaco 2026 FP1-FP3 + Qualifying: every lap with sector times and tyre info
  * The five earlier 2026 races: race laps with tyre info (long-run degradation)
  * Weather for every one of those sessions
  * The FIA "risk of rain" notices published before the Monaco race start

Writes data/monaco_strategy_raw.json (compact). The Monaco race itself is not
ingested: this is a pre-race model.
"""

import json
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from fetch_and_analyze import (  # noqa: E402
    MEETINGS,
    api_get,
    attach_tyres,
    fetch_laps,
    fetch_race_control,
    fetch_stints,
    fetch_weather,
)

OUT_PATH = ROOT / "data" / "monaco_strategy_raw.json"
MONACO_SESSIONS = {"Practice 1", "Practice 2", "Practice 3", "Qualifying"}


def _stats(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    return {
        "mean": round(statistics.mean(values), 1),
        "min": round(min(values), 1),
        "max": round(max(values), 1),
    }


def summarize_weather(samples):
    """Collapse the ~1/min weather feed for one session into a summary."""
    if not samples:
        return None
    samples = sorted(samples, key=lambda s: s.get("date") or "")
    rain = sum(1 for s in samples if s.get("rainfall"))
    return {
        "samples": len(samples),
        "air_temp": _stats([s.get("air_temperature") for s in samples]),
        "track_temp": _stats([s.get("track_temperature") for s in samples]),
        "humidity": _stats([s.get("humidity") for s in samples]),
        "wind_speed": _stats([s.get("wind_speed") for s in samples]),
        "rain_samples": rain,
        "rain_share": round(rain / len(samples), 3),
    }


def pack_stints(stints, laps):
    """Group timed laps by stint: [lap_number, tyre_age, lap_time, s1, s2, s3]."""
    groups = {}
    for lap in attach_tyres(stints, laps):
        if lap.get("lap_number") is None:
            continue
        timed = lap.get("lap_duration") is not None and not lap.get("is_pit_out_lap")
        sectors = [lap.get(f"duration_sector_{i}") for i in (1, 2, 3)]
        if not timed and not any(sectors):
            continue
        key = (lap["driver_number"], lap.get("stint"))
        g = groups.setdefault(key, {
            "driver_number": lap["driver_number"],
            "stint": lap.get("stint"),
            "compound": lap.get("compound"),
            "laps": [],
        })
        g["laps"].append([
            lap["lap_number"],
            lap.get("tyre_life"),
            lap["lap_duration"] if timed else None,
            *sectors,
        ])
    out = list(groups.values())
    for g in out:
        g["laps"].sort(key=lambda row: row[0])
    out.sort(key=lambda g: (g["driver_number"], g["stint"] if g["stint"] is not None else 999))
    return out


def rain_risk_notices(race_session):
    """FIA 'RISK OF RAIN' messages issued before the race start."""
    start = race_session.get("date_start") or ""
    notices = []
    for m in fetch_race_control(race_session["session_key"]):
        msg = m.get("message") or ""
        if "RISK OF RAIN" in msg.upper() and (m.get("date") or "") < start:
            notices.append({"date": m.get("date"), "message": msg})
    return notices


def main():
    meeting_meta = {key: (name, ctype) for key, name, _circuit, ctype in MEETINGS}
    all_sessions = [
        s for s in api_get("/sessions", {"year": 2026})
        if s["meeting_key"] in meeting_meta and not s.get("is_cancelled")
    ]

    wanted, monaco_race = [], None
    for s in all_sessions:
        name, ctype = meeting_meta[s["meeting_key"]]
        if ctype == "monaco":
            if s.get("session_name") in MONACO_SESSIONS:
                wanted.append(s)
            elif s.get("session_name") == "Race":
                monaco_race = s
        elif s.get("session_name") == "Race":
            wanted.append(s)
    wanted.sort(key=lambda s: s.get("date_start") or "")

    weather_by_session = {}
    for meeting_key in sorted({s["meeting_key"] for s in wanted}):
        print(f"  weather: {meeting_meta[meeting_key][0]}", file=sys.stderr)
        for sample in fetch_weather(meeting_key):
            weather_by_session.setdefault(sample.get("session_key"), []).append(sample)

    sessions_out = []
    for s in wanted:
        name, ctype = meeting_meta[s["meeting_key"]]
        sk = s["session_key"]
        print(f"  laps + stints: {name} {s.get('session_name')}", file=sys.stderr)
        laps = fetch_laps(sk)
        stints = fetch_stints(sk)
        kind = {"Race": "race", "Qualifying": "qualifying"}.get(s.get("session_type"), "practice")
        sessions_out.append({
            "meeting": name,
            "circuit_type": ctype,
            "session_key": sk,
            "session": s.get("session_name"),
            "kind": kind,
            "date_start": s.get("date_start"),
            "total_laps": max((l.get("lap_number") or 0 for l in laps), default=0),
            "weather": summarize_weather(weather_by_session.get(sk)),
            "stints": pack_stints(stints, laps),
        })

    payload = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "source": "OpenF1 /laps, /stints, /weather, /race_control",
        "lap_columns": ["lap_number", "tyre_age", "lap_time", "s1", "s2", "s3"],
        "rain_risk": rain_risk_notices(monaco_race) if monaco_race else [],
        "sessions": sessions_out,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_PATH, "w") as f:
        json.dump(payload, f, separators=(",", ":"))
    n_laps = sum(len(st["laps"]) for s in sessions_out for st in s["stints"])
    print(f"Wrote {OUT_PATH} ({len(sessions_out)} sessions, {n_laps} laps)", file=sys.stderr)


if __name__ == "__main__":
    main()
