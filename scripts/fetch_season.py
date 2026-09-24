#!/usr/bin/env python3
"""Fetch 2026 season data through a target round/session using FastF1."""

import json
import statistics
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from f1_utils import enable_fastf1_cache, lap_seconds  # noqa: E402

OUT_PATH = ROOT / "data" / "season_2026.json"

# Dutch GP sprint weekend — stop after Sprint Qualifying
TARGET_ROUND = 12
TARGET_EVENT = "Dutch Grand Prix"
STOP_AFTER_SESSION = "Sprint Qualifying"

CONVENTIONAL_SESSIONS = ["FP1", "FP2", "FP3", "Qualifying", "Race"]
SPRINT_SESSIONS = ["FP1", "Sprint Qualifying", "Sprint", "Qualifying", "Race"]


def driver_map(session):
    mapping = {}
    if session.results is not None and not session.results.empty:
        for _, row in session.results.iterrows():
            num = str(int(row["DriverNumber"]))
            mapping[num] = {
                "acronym": row["Abbreviation"],
                "full_name": row["FullName"],
                "team": row["TeamName"],
            }
    if session.laps is not None and not session.laps.empty:
        for _, lap in session.laps.iterrows():
            num = lap.get("DriverNumber")
            if num != num:
                continue
            num = str(int(num))
            if num not in mapping:
                mapping[num] = {
                    "acronym": str(lap.get("Driver", num)),
                    "full_name": str(lap.get("Driver", num)),
                    "team": str(lap.get("Team", "Unknown")),
                }
    return mapping


def session_results(session, session_name):
    rows = []
    if session.results is None or session.results.empty:
        return rows
    race_like = session_name in ("Race", "Sprint")
    for _, row in session.results.iterrows():
        if row.get("Position") != row.get("Position"):
            continue
        pos = row.get("Position")
        if pos is None or (isinstance(pos, float) and pos != pos):
            continue
        num = str(int(row["DriverNumber"]))
        best = row.get("Q3") or row.get("Q2") or row.get("Q1") or row.get("Time")
        status = row.get("Status")
        if race_like:
            dnf = str(status or "Finished") not in ("Finished", "Finished +1 Lap", "Finished + 1 Lap")
        else:
            dnf = False
        rows.append({
            "driver_number": int(num),
            "position": int(pos),
            "best_lap_time": lap_seconds(best),
            "dnf": dnf,
        })
    return rows


def lap_summary(session, drivers):
    by_driver = defaultdict(list)
    if session.laps is None or session.laps.empty:
        return {}
    for _, lap in session.laps.iterrows():
        if lap["LapTime"] is None:
            continue
        sec = lap_seconds(lap["LapTime"])
        if sec is None:
            continue
        num = lap.get("DriverNumber")
        if num != num:
            ac = lap.get("Driver")
            num = next((dn for dn, info in drivers.items() if info["acronym"] == ac), None)
        else:
            num = str(int(num))
        if not num:
            continue
        by_driver[num].append(sec)

    out = {}
    for dn, times in by_driver.items():
        if len(times) < 3:
            continue
        out[dn] = {
            "best": min(times),
            "mean": statistics.mean(times),
            "stdev": statistics.stdev(times) if len(times) > 1 else 0,
            "lap_count": len(times),
        }
    return out


def session_has_laps(session):
    try:
        return session.laps is not None and len(session.laps) > 0
    except Exception:
        return False


def sessions_for_event(event_format):
    fmt = str(event_format).lower()
    if "sprint" in fmt:
        return SPRINT_SESSIONS
    return CONVENTIONAL_SESSIONS


def fetch_season(max_round=TARGET_ROUND, stop_after=STOP_AFTER_SESSION):
    fastf1 = enable_fastf1_cache()
    schedule = fastf1.get_event_schedule(2026)
    all_drivers = {}
    meetings = []

    for _, event_row in schedule.iterrows():
        rnd = int(event_row["RoundNumber"])
        if rnd < 1 or rnd > max_round:
            continue
        event_name = event_row["EventName"]
        if "testing" in event_name.lower():
            continue
        event_format = event_row["EventFormat"]
        session_names = sessions_for_event(event_format)

        meeting = {
            "round": rnd,
            "name": event_name,
            "format": event_format,
            "location": event_row.get("Location"),
            "sessions": [],
        }

        session_names = sessions_for_event(event_format)
        if rnd == max_round and stop_after and stop_after in session_names:
            session_names = session_names[: session_names.index(stop_after) + 1]

        for sess_name in session_names:
            try:
                session = fastf1.get_session(2026, rnd, sess_name)
                session.load()
            except Exception as exc:
                print(f"  skip {event_name} {sess_name}: {exc}", file=sys.stderr)
                continue

            if not session_has_laps(session):
                print(f"  empty {event_name} {sess_name}", file=sys.stderr)
                continue

            drivers = driver_map(session)
            all_drivers.update(drivers)
            laps = lap_summary(session, drivers)
            results = session_results(session, sess_name)

            meeting["sessions"].append({
                "name": sess_name,
                "type": f"{sess_name}",
                "lap_drivers": len(laps),
                "results": results,
                "laps": laps,
            })
            print(f"  ✓ R{rnd} {event_name} — {sess_name} ({len(laps)} drivers)", file=sys.stderr)

        if meeting["sessions"]:
            meetings.append(meeting)

    return {
        "generated": datetime.utcnow().isoformat(),
        "source": "FastF1",
        "target": f"Round {max_round} through {stop_after}",
        "drivers": all_drivers,
        "meetings": meetings,
    }


def main():
    print(f"Fetching 2026 season through {TARGET_EVENT} {STOP_AFTER_SESSION}...", file=sys.stderr)
    data = fetch_season()
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_PATH, "w") as f:
        json.dump(data, f, indent=2)
    print(f"Wrote {OUT_PATH} ({len(data['meetings'])} meetings, {len(data['drivers'])} drivers)", file=sys.stderr)


if __name__ == "__main__":
    main()
