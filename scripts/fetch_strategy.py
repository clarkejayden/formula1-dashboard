#!/usr/bin/env python3
"""Fetch tyre-stint, lap and weather data for the Strategy & Sectors tab.

For each round of the 2026 calendar this pulls, from OpenF1, every session of
the weekend: laps with sector times and tyre info, weather, qualifying results,
race pit-lane times and the FIA "risk of rain" notices issued before the race.

Writes one compact file per round to data/strategy/raw/round_NN.json, then
rebuilds the insights for every round that could be affected.

Usage:
  python3 scripts/fetch_strategy.py --missing      # rounds not fetched yet (default)
  python3 scripts/fetch_strategy.py --round 6 7    # specific rounds
  python3 scripts/fetch_strategy.py --all          # re-fetch everything
"""

import argparse
import json
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from fetch_and_analyze import (  # noqa: E402
    api_get,
    attach_tyres,
    fetch_laps,
    fetch_pit,
    fetch_race_control,
    fetch_session_result,
    fetch_stints,
    fetch_weather,
)

YEAR = 2026
RAW_DIR = ROOT / "data" / "strategy" / "raw"
SESSION_KIND = {
    "Practice 1": "practice", "Practice 2": "practice", "Practice 3": "practice",
    "Sprint Qualifying": "qualifying", "Qualifying": "qualifying",
    "Sprint": "sprint", "Race": "race",
}


def raw_path(rnd):
    return RAW_DIR / f"round_{rnd:02d}.json"


def calendar():
    """2026 rounds in order: [(round, meeting dict)], skipping tests and cancelled events."""
    meetings = [
        m for m in api_get("/meetings", {"year": YEAR})
        if "Grand Prix" in (m.get("meeting_name") or "") and not m.get("is_cancelled")
    ]
    sessions = api_get("/sessions", {"year": YEAR})
    live = {s["meeting_key"] for s in sessions if not s.get("is_cancelled")}
    meetings = sorted((m for m in meetings if m["meeting_key"] in live), key=lambda m: m["date_start"])
    by_meeting = {}
    for s in sessions:
        if not s.get("is_cancelled") and s.get("session_name") in SESSION_KIND:
            by_meeting.setdefault(s["meeting_key"], []).append(s)
    return [(i, m, sorted(by_meeting.get(m["meeting_key"], []), key=lambda s: s["date_start"]))
            for i, m in enumerate(meetings, 1)]


def _stats(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    return {"mean": round(statistics.mean(values), 1), "min": round(min(values), 1), "max": round(max(values), 1)}


def summarize_weather(samples):
    """Collapse the ~1/min weather feed for one session into a summary."""
    if not samples:
        return None
    rain = sum(1 for s in samples if s.get("rainfall"))
    return {
        "samples": len(samples),
        "air_temp": _stats([s.get("air_temperature") for s in samples]),
        "track_temp": _stats([s.get("track_temperature") for s in samples]),
        "humidity": _stats([s.get("humidity") for s in samples]),
        "wind_speed": _stats([s.get("wind_speed") for s in samples]),
        "rain_share": round(rain / len(samples), 3),
    }


def pack_stints(stints, laps):
    """Group laps by stint: [lap_number, tyre_age, lap_time, s1, s2, s3]."""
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
        g["laps"].append([lap["lap_number"], lap.get("tyre_life"),
                          lap["lap_duration"] if timed else None, *sectors])
    out = list(groups.values())
    for g in out:
        g["laps"].sort(key=lambda row: row[0])
    out.sort(key=lambda g: (g["driver_number"], g["stint"] if g["stint"] is not None else 999))
    return out


def best_time(result):
    dur = result.get("duration")
    if isinstance(dur, list):
        dur = [d for d in dur if d is not None]
        return min(dur) if dur else None
    return float(dur) if dur is not None else None


def fetch_round(rnd, meeting, sessions):
    now = datetime.now(timezone.utc).isoformat()
    started = [s for s in sessions if (s.get("date_start") or "9") <= now]
    if not started:
        return None
    key = meeting["meeting_key"]
    print(f"Round {rnd}: {meeting['meeting_name']} ({len(started)} sessions)", file=sys.stderr)

    drivers = {}
    for d in api_get("/drivers", {"meeting_key": key}):
        drivers[str(d["driver_number"])] = {
            "acronym": d.get("name_acronym"),
            "full_name": d.get("full_name"),
            "team": d.get("team_name"),
            "team_color": "#" + d["team_colour"] if d.get("team_colour") else "#888888",
        }

    weather = {}
    for sample in fetch_weather(key):
        weather.setdefault(sample.get("session_key"), []).append(sample)

    out_sessions, rain_risk = [], []
    for s in started:
        sk, name = s["session_key"], s["session_name"]
        kind = SESSION_KIND[name]
        laps = fetch_laps(sk)
        if not laps:
            continue
        entry = {
            "session_key": sk,
            "session": name,
            "kind": kind,
            "date_start": s.get("date_start"),
            "total_laps": max((l.get("lap_number") or 0 for l in laps), default=0),
            "weather": summarize_weather(weather.get(sk)),
            "stints": pack_stints(fetch_stints(sk), laps),
        }
        if kind == "qualifying":
            entry["results"] = [
                {"driver_number": r.get("driver_number"), "position": r.get("position"), "best": best_time(r)}
                for r in fetch_session_result(sk)
            ]
        if kind == "race":
            entry["pit_lane"] = [
                [p.get("driver_number"), p.get("lane_duration") or p.get("pit_duration")]
                for p in fetch_pit(sk) if (p.get("lane_duration") or p.get("pit_duration"))
            ]
            start = s.get("date_start") or ""
            for m in fetch_race_control(sk):
                msg = m.get("message") or ""
                if "RISK OF RAIN" in msg.upper() and (m.get("date") or "") < start:
                    rain_risk.append({"date": m.get("date"), "message": msg})
        out_sessions.append(entry)

    if not out_sessions:
        return None
    return {
        "generated": now,
        "source": "OpenF1 /laps, /stints, /weather, /session_result, /pit, /race_control",
        "round": rnd,
        "name": meeting["meeting_name"],
        "location": meeting.get("location"),
        "meeting_key": key,
        "date_start": meeting.get("date_start"),
        "complete": len(started) == len(sessions) and any(s["kind"] == "race" for s in out_sessions),
        "lap_columns": ["lap_number", "tyre_age", "lap_time", "s1", "s2", "s3"],
        "drivers": drivers,
        "rain_risk": rain_risk,
        "sessions": out_sessions,
    }


def is_complete(rnd):
    try:
        return json.loads(raw_path(rnd).read_text()).get("complete", False)
    except (OSError, ValueError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--round", type=int, nargs="+", help="round numbers to fetch")
    group.add_argument("--all", action="store_true", help="re-fetch every round")
    group.add_argument("--missing", action="store_true", help="fetch rounds without complete data (default)")
    parser.add_argument("--no-build", action="store_true", help="skip rebuilding insights")
    args = parser.parse_args()

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    fetched = []
    for rnd, meeting, sessions in calendar():
        if args.round and rnd not in args.round:
            continue
        if not args.round and not args.all and is_complete(rnd):
            continue
        data = fetch_round(rnd, meeting, sessions)
        if data is None:
            continue
        with open(raw_path(rnd), "w") as f:
            json.dump(data, f, separators=(",", ":"))
        fetched.append(rnd)

    print(f"Fetched rounds: {fetched or 'none'}", file=sys.stderr)
    if fetched and not args.no_build:
        from build_insights import build_rounds
        # a round's race feeds the tyre model of every later round
        build_rounds(from_round=min(fetched))


if __name__ == "__main__":
    main()
