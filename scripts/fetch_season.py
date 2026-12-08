#!/usr/bin/env python3
"""Fetch 2026 season data through a target round/session using FastF1."""

import json
import statistics
import sys
from collections import defaultdict
from copy import deepcopy
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from f1_utils import enable_fastf1_cache, lap_seconds  # noqa: E402

OUT_PATH = ROOT / "data" / "season_2026.json"

DEFAULT_MAX_ROUND = 24
TARGET_ROUND = DEFAULT_MAX_ROUND
TARGET_EVENT = None
STOP_AFTER_SESSION = None

# Sessions required by predict_calendar (skip FP2 and other unused practice)
CONVENTIONAL_SESSIONS = ["FP1", "FP3", "Qualifying", "Race"]
SPRINT_SESSIONS = ["FP1", "Sprint Qualifying", "Sprint", "Qualifying", "Race"]

SESSION_ORDER = {
    "FP1": 0,
    "FP2": 1,
    "FP3": 2,
    "Sprint Qualifying": 3,
    "Sprint": 4,
    "Qualifying": 5,
    "Race": 6,
}


def load_session_minimal(session):
    session.load(laps=True, telemetry=False, weather=False, messages=False)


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


def is_finisher_status(status):
    """Lapped and '+N Lap(s)' cars took the flag and are not DNFs."""
    s = status.strip()
    return s in ("", "Finished", "Lapped") or s.startswith("+") or s.startswith("Finished")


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
        status = str(row.get("Status") or "")
        dnf = race_like and not is_finisher_status(status)
        rows.append({
            "driver_number": int(num),
            "position": int(pos),
            "best_lap_time": lap_seconds(best),
            "status": status,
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


def schedule_entries(schedule_df):
    entries = []
    for _, event_row in schedule_df.iterrows():
        rnd = int(event_row["RoundNumber"])
        if rnd < 1:
            continue
        name = event_row["EventName"]
        if "testing" in name.lower():
            continue
        entries.append({
            "round": rnd,
            "name": name,
            "location": event_row.get("Location"),
            "format": event_row.get("EventFormat"),
            "country": event_row.get("Country"),
            "event_date": str(event_row.get("EventDate", "")),
        })
    return entries


def schedule_by_round(schedule_df):
    out = {}
    for _, event_row in schedule_df.iterrows():
        rnd = int(event_row["RoundNumber"])
        if rnd < 1 or "testing" in str(event_row["EventName"]).lower():
            continue
        out[rnd] = event_row
    return out


def sort_sessions(sessions):
    return sorted(sessions, key=lambda s: SESSION_ORDER.get(s["name"], 99))


def merge_meeting(existing_meeting, fetched_meeting):
    if not existing_meeting:
        return fetched_meeting
    by_name = {s["name"]: s for s in existing_meeting.get("sessions", [])}
    for sess in fetched_meeting.get("sessions", []):
        by_name[sess["name"]] = sess
    merged = deepcopy(existing_meeting)
    merged["sessions"] = sort_sessions(list(by_name.values()))
    merged["format"] = fetched_meeting.get("format", merged.get("format"))
    merged["location"] = fetched_meeting.get("location", merged.get("location"))
    return merged


def merge_season(existing, fetched):
    if not existing:
        return fetched

    merged = deepcopy(existing)
    merged["generated"] = fetched["generated"]
    merged["source"] = fetched["source"]
    merged["target"] = fetched.get("target", merged.get("target"))
    merged["schedule"] = fetched.get("schedule") or merged.get("schedule", [])
    merged["drivers"] = {**merged.get("drivers", {}), **fetched.get("drivers", {})}

    by_round = {m["round"]: m for m in merged.get("meetings", [])}
    for m in fetched.get("meetings", []):
        by_round[m["round"]] = merge_meeting(by_round.get(m["round"]), m)
    merged["meetings"] = sorted(by_round.values(), key=lambda x: x["round"])
    return merged


def fetch_meeting(fastf1, event_row, stop_after=None, year=2026):
    rnd = int(event_row["RoundNumber"])
    event_name = event_row["EventName"]
    event_format = event_row["EventFormat"]
    session_names = sessions_for_event(event_format)
    if stop_after and stop_after in session_names:
        session_names = session_names[: session_names.index(stop_after) + 1]

    meeting = {
        "round": rnd,
        "name": event_name,
        "format": event_format,
        "location": event_row.get("Location"),
        "sessions": [],
    }
    drivers_local = {}

    for sess_name in session_names:
        try:
            session = fastf1.get_session(year, rnd, sess_name)
            load_session_minimal(session)
        except Exception as exc:
            print(f"  skip R{rnd} {event_name} {sess_name}: {exc}", file=sys.stderr)
            continue

        if not session_has_laps(session):
            print(f"  empty R{rnd} {event_name} {sess_name}", file=sys.stderr)
            continue

        drivers = driver_map(session)
        drivers_local.update(drivers)
        laps = lap_summary(session, drivers)
        results = session_results(session, sess_name)

        meeting["sessions"].append({
            "name": sess_name,
            "type": sess_name,
            "lap_drivers": len(laps),
            "results": results,
            "laps": laps,
        })
        print(f"  ✓ R{rnd} {event_name} — {sess_name} ({len(laps)} drivers)", file=sys.stderr)

    if not meeting["sessions"]:
        return None, {}
    meeting["sessions"] = sort_sessions(meeting["sessions"])
    return meeting, drivers_local


def session_by_name(meeting, name):
    if not meeting:
        return None
    for s in meeting.get("sessions", []):
        if s["name"] == name:
            return s
    return None


def race_completed(meeting):
    if not meeting:
        return False
    race = session_by_name(meeting, "Race")
    return bool(race and race.get("results"))


def frontier_round(existing, schedule_map):
    """First calendar round without a completed race in stored data."""
    for rnd in sorted(schedule_map.keys()):
        meeting = None
        if existing:
            meeting = next((m for m in existing.get("meetings", []) if m["round"] == rnd), None)
        if not race_completed(meeting):
            return rnd
    return max(schedule_map.keys())


def rounds_to_fetch(existing, schedule_map, *, incremental=True, full=False):
    scheduled = sorted(schedule_map.keys())
    if not scheduled:
        return []

    if full:
        if existing and existing.get("meetings"):
            rounds = sorted({m["round"] for m in existing["meetings"]})
            front = frontier_round(existing, schedule_map)
            if front not in rounds:
                rounds.append(front)
            return sorted(set(rounds))
        return [r for r in scheduled if r <= min(12, max(scheduled))]

    if not existing or not existing.get("meetings"):
        cap = max(12, frontier_round(existing or {}, schedule_map))
        return [r for r in scheduled if r <= min(cap, max(scheduled))]

    front = frontier_round(existing, schedule_map)
    rounds = [front]
    if front + 1 in schedule_map:
        rounds.append(front + 1)
    return sorted(set(rounds))


def fetch_rounds(fastf1, schedule_df, round_numbers, stop_after=STOP_AFTER_SESSION):
    schedule_map = schedule_by_round(schedule_df)
    meetings = []
    all_drivers = {}
    for rnd in round_numbers:
        event_row = schedule_map.get(rnd)
        if event_row is None:
            continue
        stop = stop_after if rnd == max(round_numbers) else None
        meeting, drivers = fetch_meeting(fastf1, event_row, stop_after=stop)
        if meeting:
            meetings.append(meeting)
            all_drivers.update(drivers)
    return meetings, all_drivers


def fetch_season(max_round=TARGET_ROUND, stop_after=STOP_AFTER_SESSION, round_numbers=None):
    fastf1 = enable_fastf1_cache()
    schedule = fastf1.get_event_schedule(2026)
    schedule_map = schedule_by_round(schedule)

    if round_numbers is None:
        round_numbers = [r for r in sorted(schedule_map.keys()) if r <= max_round]

    meetings, all_drivers = fetch_rounds(fastf1, schedule, round_numbers, stop_after=stop_after)

    return {
        "generated": datetime.utcnow().isoformat(),
        "source": "FastF1",
        "target": f"rounds {round_numbers}" + (f" through {stop_after}" if stop_after else ""),
        "schedule": schedule_entries(schedule),
        "drivers": all_drivers,
        "meetings": meetings,
    }


def load_season_file(path=OUT_PATH):
    if not path.exists():
        return None
    with open(path) as f:
        return json.load(f)


def save_season(data, path=OUT_PATH):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
    return path


def refresh_season(*, incremental=True, full=False, max_round=DEFAULT_MAX_ROUND):
    """Update season file. Incremental = latest round (+ next); full = all stored rounds."""
    existing = load_season_file()
    fastf1 = enable_fastf1_cache()
    schedule = fastf1.get_event_schedule(2026)
    schedule_map = schedule_by_round(schedule)

    if full:
        round_numbers = rounds_to_fetch(existing, schedule_map, incremental=False, full=True)
    elif incremental:
        round_numbers = rounds_to_fetch(existing, schedule_map, incremental=True, full=False)
    else:
        round_numbers = [r for r in sorted(schedule_map.keys()) if r <= max_round]

    if not round_numbers:
        if existing:
            existing["generated"] = datetime.utcnow().isoformat()
            save_season(existing)
            return existing
        return fetch_season(max_round=max_round)

    fetched = fetch_season(round_numbers=round_numbers)
    merged = merge_season(existing, fetched)
    save_season(merged)
    return merged


def main():
    label = TARGET_EVENT or f"round {TARGET_ROUND}"
    extra = f" through {STOP_AFTER_SESSION}" if STOP_AFTER_SESSION else ""
    print(f"Fetching 2026 season ({label}{extra})...", file=sys.stderr)
    data = refresh_season(incremental=False, full=True, max_round=TARGET_ROUND)
    print(
        f"Wrote {OUT_PATH} ({len(data['meetings'])} meetings, "
        f"{len(data.get('schedule', []))} on calendar)",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
