#!/usr/bin/env python3
"""Fetch last 5 GP data from OpenF1 and compute Monaco pre-race intelligence metrics."""

import json
import math
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "data" / "analysis_raw.json"

BASE = "https://api.openf1.org/v1"
REQUEST_DELAY = 0.35  # seconds between API calls to avoid 429

# Last 5 GPs + Monaco FP1/FP2 (round 6 weekend)
MEETINGS = [
    (1279, "Australian GP", "Melbourne", "street"),
    (1280, "Chinese GP", "Shanghai", "permanent"),
    (1281, "Japanese GP", "Suzuka", "permanent"),
    (1284, "Miami GP", "Miami", "street"),
    (1285, "Canadian GP", "Montreal", "street"),
    (1286, "Monaco GP", "Monte Carlo", "monaco"),
]

MONACO_FP_SESSIONS = {"Practice 1", "Practice 2", "Practice 3"}

SESSION_TYPES = ["Practice 1", "Practice 2", "Practice 3", "Sprint Qualifying",
                 "Sprint", "Qualifying", "Race"]


def api_get(path, params=None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    time.sleep(REQUEST_DELAY)
    for attempt in range(5):
        try:
            with urllib.request.urlopen(url, timeout=90) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 4:
                time.sleep(5 * (attempt + 1))
                continue
            if attempt == 4:
                raise
            time.sleep(2 + attempt)
        except Exception:
            if attempt == 4:
                raise
            time.sleep(2 + attempt)
    return []


def fetch_all_sessions():
    sessions_by_meeting = defaultdict(list)
    all_sessions = api_get("/sessions", {"year": 2026})
    meeting_keys = {m[0] for m in MEETINGS}
    for s in all_sessions:
        if s["meeting_key"] in meeting_keys and not s.get("is_cancelled"):
            sessions_by_meeting[s["meeting_key"]].append(s)
    return sessions_by_meeting


def fetch_drivers_for_meeting(meeting_key):
    return api_get("/drivers", {"meeting_key": meeting_key})


def fetch_laps(session_key):
    return api_get("/laps", {"session_key": session_key})


def fetch_stints(session_key):
    return api_get("/stints", {"session_key": session_key})


def fetch_weather(meeting_key):
    return api_get("/weather", {"meeting_key": meeting_key})


def fetch_race_control(session_key):
    return api_get("/race_control", {"session_key": session_key})


def attach_tyres(stints, laps):
    """Join stints onto laps.

    OpenF1 /laps carries no tyre fields, so each lap gets `stint`, `compound`
    and `tyre_life` (laps the set had done before this lap) from the /stints
    record covering its lap number. Laps outside any stint keep None.
    """
    by_driver = defaultdict(list)
    for st in stints or []:
        if st.get("lap_start") is None or st.get("lap_end") is None:
            continue
        by_driver[st["driver_number"]].append(st)
    out = []
    for lap in laps or []:
        lap = dict(lap)
        lap.setdefault("stint", None)
        lap.setdefault("compound", None)
        lap.setdefault("tyre_life", None)
        n = lap.get("lap_number")
        if n is not None:
            for st in by_driver.get(lap.get("driver_number"), []):
                if st["lap_start"] <= n <= st["lap_end"]:
                    lap["stint"] = st.get("stint_number")
                    lap["compound"] = st.get("compound")
                    lap["tyre_life"] = (st.get("tyre_age_at_start") or 0) + n - st["lap_start"]
                    break
        out.append(lap)
    return out


def fetch_session_result(session_key):
    return api_get("/session_result", {"session_key": session_key})


def fetch_pit(session_key):
    return api_get("/pit", {"session_key": session_key})


def fetch_car_data_sample(session_key, driver_number, sample_secs=30):
    """Sample car telemetry for driving style signature."""
    try:
        data = api_get("/car_data", {
            "session_key": session_key,
            "driver_number": driver_number,
        })
        if not data:
            return None
        # subsample every Nth point
        step = max(1, len(data) // 500)
        sample = data[::step][:500]
        throttles = [d["throttle"] for d in sample if d.get("throttle") is not None]
        brakes = [d["brake"] for d in sample if d.get("brake") is not None]
        speeds = [d["speed"] for d in sample if d.get("speed") is not None]
        drs = [d.get("drs", 0) for d in sample]
        return {
            "throttle_mean": statistics.mean(throttles) if throttles else None,
            "throttle_max_pct": max(throttles) if throttles else None,
            "brake_events": sum(1 for b in brakes if b and b > 0),
            "speed_mean": statistics.mean(speeds) if speeds else None,
            "speed_max": max(speeds) if speeds else None,
            "drs_active_pct": 100 * sum(1 for d in drs if d > 0) / len(drs) if drs else 0,
        }
    except Exception:
        return None


def parse_lap_time(t):
    if t is None:
        return None
    if isinstance(t, (int, float)):
        return float(t)
    return None


def team_from_driver(drivers_map, driver_number):
    d = drivers_map.get(driver_number, {})
    return d.get("team_name") or d.get("team") or "Unknown"


def acronym_from_driver(drivers_map, driver_number):
    d = drivers_map.get(driver_number, {})
    return d.get("name_acronym") or d.get("broadcast_name", "").strip() or str(driver_number)


def analyze_laps(laps, drivers_map):
    """Per-driver lap analysis."""
    by_driver = defaultdict(list)
    for lap in laps:
        if lap.get("lap_duration") is None or lap.get("is_pit_out_lap") or lap.get("is_pit_in_lap"):
            continue
        dur = parse_lap_time(lap["lap_duration"])
        if dur is None or dur < 30 or dur > 200:
            continue
        dn = lap["driver_number"]
        by_driver[dn].append({
            "duration": dur,
            "s1": lap.get("duration_sector_1"),
            "s2": lap.get("duration_sector_2"),
            "s3": lap.get("duration_sector_3"),
            "compound": lap.get("compound"),
            "tyre_age": lap.get("tyre_life"),
            "lap_number": lap.get("lap_number"),
            "stint": lap.get("stint"),
            "i1_speed": lap.get("i1_speed"),
            "i2_speed": lap.get("i2_speed"),
            "st_speed": lap.get("st_speed"),
            "is_valid": not lap.get("segments_sector_1") or True,
        })

    results = {}
    for dn, laps_list in by_driver.items():
        if len(laps_list) < 3:
            continue
        durations = [l["duration"] for l in laps_list]
        results[dn] = {
            "acronym": acronym_from_driver(drivers_map, dn),
            "team": team_from_driver(drivers_map, dn),
            "best": min(durations),
            "mean": statistics.mean(durations),
            "stdev": statistics.stdev(durations) if len(durations) > 1 else 0,
            "lap_count": len(laps_list),
            "sectors": {
                "s1": [l["s1"] for l in laps_list if l["s1"]],
                "s2": [l["s2"] for l in laps_list if l["s2"]],
                "s3": [l["s3"] for l in laps_list if l["s3"]],
            },
            "speed_traps": {
                "i1": [l["i1_speed"] for l in laps_list if l["i1_speed"]],
                "i2": [l["i2_speed"] for l in laps_list if l["i2_speed"]],
                "st": [l["st_speed"] for l in laps_list if l["st_speed"]],
            },
            "laps": laps_list,
        }
    return results


def stint_degradation(stints, laps):
    """Compute degradation per stint from lap data."""
    deg = defaultdict(list)
    laps_by_stint = defaultdict(list)
    for lap in laps:
        if lap.get("lap_duration") and lap.get("stint") is not None and not lap.get("is_pit_out_lap"):
            dur = parse_lap_time(lap["lap_duration"])
            if dur and 30 < dur < 200:
                key = (lap["driver_number"], lap["stint"])
                laps_by_stint[key].append((lap.get("tyre_life", 0), dur, lap.get("compound")))

    for (dn, stint), lap_data in laps_by_stint.items():
        if len(lap_data) < 5:
            continue
        # drop traffic / safety-car / cool-down laps before fitting
        median = statistics.median(x[1] for x in lap_data)
        lap_data = [x for x in lap_data if x[1] <= median * 1.05]
        if len(lap_data) < 5:
            continue
        lap_data.sort(key=lambda x: x[0])
        ages = [x[0] for x in lap_data]
        times = [x[1] for x in lap_data]
        compound = lap_data[0][2]
        # linear fit degradation
        n = len(times)
        if n < 5:
            continue
        x_mean = statistics.mean(ages)
        y_mean = statistics.mean(times)
        num = sum((ages[i] - x_mean) * (times[i] - y_mean) for i in range(n))
        den = sum((ages[i] - x_mean) ** 2 for i in range(n))
        slope = num / den if den else 0
        deg[dn].append({"stint": stint, "compound": compound, "deg_per_lap": slope, "stint_laps": n})

    return deg


def main():
    print("Fetching OpenF1 data for last 5 GPs...", file=sys.stderr)
    sessions_by_meeting = fetch_all_sessions()

    all_data = {
        "meetings": [],
        "drivers": {},
        "analysis": {
            "team": defaultdict(lambda: defaultdict(list)),
            "driver": defaultdict(lambda: {
                "laps": [], "sectors": {"s1": [], "s2": [], "s3": []}
            }),
            "quali_delta": defaultdict(list),
            "race_delta": defaultdict(list),
            "pit_times": defaultdict(list),
            "degradation": defaultdict(list),
            "session_results": [],
            "telemetry": defaultdict(list),
        },
    }

    for meeting_key, name, circuit, ctype in MEETINGS:
        print(f"  Processing {name}...", file=sys.stderr)
        drivers = fetch_drivers_for_meeting(meeting_key)
        drivers_map = {d["driver_number"]: d for d in drivers}
        for dn, d in drivers_map.items():
            all_data["drivers"][dn] = {
                "acronym": d.get("name_acronym"),
                "team": d.get("team_name"),
                "full_name": d.get("full_name"),
            }

        meeting_data = {"key": meeting_key, "name": name, "circuit": circuit, "type": ctype, "sessions": []}

        sessions = sessions_by_meeting.get(meeting_key, [])
        if ctype == "monaco":
            sessions = [s for s in sessions if s.get("session_name") in MONACO_FP_SESSIONS]
        for sess in sorted(sessions, key=lambda x: x.get("date_start", "")):
            sk = sess["session_key"]
            stype = sess.get("session_name") or sess.get("session_type")
            stype_full = f"{sess.get('session_type')} {sess.get('session_name', '')}".strip()

            laps_raw = fetch_laps(sk)
            is_race = sess.get("session_type") == "Race"
            is_quali = sess.get("session_type") == "Qualifying"
            stints_raw = fetch_stints(sk) if (is_race or is_quali or "Practice" in stype_full) else []
            results_raw = fetch_session_result(sk) if (is_race or is_quali) else []
            pits_raw = fetch_pit(sk) if is_race else []

            laps_raw = attach_tyres(stints_raw, laps_raw)
            lap_analysis = analyze_laps(laps_raw, drivers_map)
            deg = stint_degradation(stints_raw, laps_raw)

            sess_entry = {
                "session_key": sk,
                "type": stype_full,
                "lap_drivers": len(lap_analysis),
                "results": results_raw,
                "pits": pits_raw,
            }
            meeting_data["sessions"].append(sess_entry)

            # Aggregate per team speed traps (proxy for drag/setup)
            for dn, la in lap_analysis.items():
                team = la["team"]
                all_data["analysis"]["driver"][dn]["laps"].append({
                    "meeting": name,
                    "session": stype_full,
                    "best": la["best"],
                    "mean": la["mean"],
                    "stdev": la["stdev"],
                    "circuit_type": ctype,
                })
                if la["speed_traps"]["st"]:
                    all_data["analysis"]["team"][team]["speed_trap"].append({
                        "meeting": name,
                        "circuit_type": ctype,
                        "max_st": max(la["speed_traps"]["st"]),
                        "session": stype_full,
                    })
                for sector, vals in la["sectors"].items():
                    if vals:
                        all_data["analysis"]["driver"][dn]["sectors"][sector].append({
                            "meeting": name,
                            "best": min(vals),
                            "mean": statistics.mean(vals),
                            "session": stype_full,
                            "circuit_type": ctype,
                        })

            for dn, deg_list in deg.items():
                for d in deg_list:
                    all_data["analysis"]["degradation"][dn].append({
                        "meeting": name,
                        **d,
                    })

            # Teammate deltas for Qualifying and Race
            if "Qualifying" in stype_full or sess.get("session_type") == "Qualifying":
                if results_raw:
                    def best_quali_time(r):
                        for key in ("q3", "q2", "q1", "duration"):
                            val = r.get(key)
                            if val is None:
                                continue
                            if isinstance(val, list):
                                valid = [v for v in val if v is not None]
                                if valid:
                                    return min(valid)
                            else:
                                return float(val)
                        return None

                    by_team = defaultdict(list)
                    for r in results_raw:
                        dn = r.get("driver_number")
                        t = best_quali_time(r)
                        if dn and t is not None:
                            by_team[team_from_driver(drivers_map, dn)].append((dn, t))
                    for team, pair in by_team.items():
                        if len(pair) == 2:
                            pair.sort(key=lambda x: x[1])
                            delta = pair[1][1] - pair[0][1]
                            all_data["analysis"]["quali_delta"][pair[0][0]].append({
                                "meeting": name, "delta": delta, "faster": pair[0][0]
                            })
                            all_data["analysis"]["quali_delta"][pair[1][0]].append({
                                "meeting": name, "delta": -delta, "faster": pair[0][0]
                            })

            if "Race" in stype_full:
                for r in results_raw or []:
                    all_data["analysis"]["session_results"].append({
                        "meeting": name,
                        "circuit_type": ctype,
                        "driver_number": r.get("driver_number"),
                        "position": r.get("position"),
                        "dnf": r.get("dnf"),
                        "grid": r.get("starting_position"),
                    })
                for p in pits_raw or []:
                    if p.get("pit_duration"):
                        dn = p.get("driver_number")
                        all_data["analysis"]["pit_times"][team_from_driver(drivers_map, dn)].append(
                            p["pit_duration"]
                        )

        all_data["meetings"].append(meeting_data)

    # Car telemetry omitted (OpenF1 car_data is high-volume); infer style from sector/speed-trap deltas

    out_path = OUT_PATH
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # convert defaultdicts
    def dd_to_dict(d):
        if isinstance(d, defaultdict):
            return {k: dd_to_dict(v) for k, v in d.items()}
        return d

    serializable = {
        "generated": datetime.utcnow().isoformat(),
        "meetings": all_data["meetings"],
        "drivers": all_data["drivers"],
        "analysis": dd_to_dict(all_data["analysis"]),
    }
    with open(out_path, "w") as f:
        json.dump(serializable, f, indent=2, default=str)
    print(f"Wrote {out_path}", file=sys.stderr)
    return out_path


if __name__ == "__main__":
    main()
