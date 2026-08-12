#!/usr/bin/env python3
"""Fetch Monaco 2026 weekend sessions (FP1–FP3 + Qualifying) into analysis_raw.json."""

import json
import statistics
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from fetch_and_analyze import (  # noqa: E402
    analyze_laps,
    api_get,
    fetch_drivers_for_meeting,
    fetch_laps,
    fetch_session_result,
)

DATA_PATH = ROOT / "data" / "analysis_raw.json"
MONACO_KEY = 1286
MONACO_SESSIONS = {"Practice 1", "Practice 2", "Practice 3", "Qualifying"}


def ingest_lap_session(analysis, drivers_map, meeting_data, sess, lap_analysis, ctype="monaco"):
    sk = sess["session_key"]
    stype_full = f"{sess.get('session_type')} {sess.get('session_name', '')}".strip()
    meeting_data["sessions"].append({
        "session_key": sk,
        "type": stype_full,
        "lap_drivers": len(lap_analysis),
        "results": [],
        "pits": [],
    })
    for dn, la in lap_analysis.items():
        sdn = str(dn)
        if sdn not in analysis["driver"]:
            analysis["driver"][sdn] = {"laps": [], "sectors": {"s1": [], "s2": [], "s3": []}}
        team = la["team"]
        analysis["driver"][sdn]["laps"].append({
            "meeting": "Monaco GP",
            "session": stype_full,
            "best": la["best"],
            "mean": la["mean"],
            "stdev": la["stdev"],
            "circuit_type": ctype,
        })
        if la["speed_traps"]["st"]:
            analysis["team"][team]["speed_trap"].append({
                "meeting": "Monaco GP",
                "circuit_type": ctype,
                "max_st": max(la["speed_traps"]["st"]),
                "session": stype_full,
            })
        for sector, vals in la["sectors"].items():
            if vals:
                analysis["driver"][sdn]["sectors"][sector].append({
                    "meeting": "Monaco GP",
                    "best": min(vals),
                    "mean": statistics.mean(vals),
                    "session": stype_full,
                    "circuit_type": ctype,
                })


def main():
    if not DATA_PATH.exists():
        raise SystemExit("Run fetch_and_analyze.py first.")

    with open(DATA_PATH) as f:
        data = json.load(f)

    data["meetings"] = [m for m in data["meetings"] if m.get("name") != "Monaco GP"]
    analysis = data["analysis"]
    for dn in list(analysis["driver"].keys()):
        analysis["driver"][dn]["laps"] = [
            l for l in analysis["driver"][dn]["laps"] if l.get("meeting") != "Monaco GP"
        ]
        for sec in ("s1", "s2", "s3"):
            analysis["driver"][dn]["sectors"][sec] = [
                s for s in analysis["driver"][dn]["sectors"][sec]
                if s.get("meeting") != "Monaco GP"
            ]
    for team in list(analysis["team"].keys()):
        analysis["team"][team]["speed_trap"] = [
            t for t in analysis["team"][team]["speed_trap"]
            if t.get("meeting") != "Monaco GP"
        ]

    drivers_map = {d["driver_number"]: d for d in fetch_drivers_for_meeting(MONACO_KEY)}
    for dn, d in drivers_map.items():
        data["drivers"][str(dn)] = {
            "acronym": d.get("name_acronym"),
            "team": d.get("team_name"),
            "full_name": d.get("full_name"),
        }

    sessions = api_get("/sessions", {"meeting_key": MONACO_KEY})
    sessions = [
        s for s in sessions
        if s.get("session_name") in MONACO_SESSIONS and not s.get("is_cancelled")
    ]

    meeting_data = {
        "key": MONACO_KEY,
        "name": "Monaco GP",
        "circuit": "Monte Carlo",
        "type": "monaco",
        "sessions": [],
    }

    print(f"Fetching Monaco sessions ({len(sessions)})...", file=sys.stderr)
    for sess in sorted(sessions, key=lambda x: x.get("date_start", "")):
        sk = sess["session_key"]
        stype_full = f"{sess.get('session_type')} {sess.get('session_name', '')}".strip()
        is_quali = sess.get("session_type") == "Qualifying"

        if is_quali:
            results_raw = fetch_session_result(sk)
            laps_raw = fetch_laps(sk)
            lap_analysis = analyze_laps(laps_raw, drivers_map)
            meeting_data["sessions"].append({
                "session_key": sk,
                "type": stype_full,
                "lap_drivers": len(lap_analysis),
                "results": results_raw,
                "pits": [],
            })
            for dn, la in lap_analysis.items():
                sdn = str(dn)
                if sdn not in analysis["driver"]:
                    analysis["driver"][sdn] = {"laps": [], "sectors": {"s1": [], "s2": [], "s3": []}}
                team = la["team"]
                analysis["driver"][sdn]["laps"].append({
                    "meeting": "Monaco GP",
                    "session": stype_full,
                    "best": la["best"],
                    "mean": la["mean"],
                    "stdev": la["stdev"],
                    "circuit_type": "monaco",
                })
                for sector, vals in la["sectors"].items():
                    if vals:
                        analysis["driver"][sdn]["sectors"][sector].append({
                            "meeting": "Monaco GP",
                            "best": min(vals),
                            "mean": statistics.mean(vals),
                            "session": stype_full,
                            "circuit_type": "monaco",
                        })
        else:
            laps_raw = fetch_laps(sk)
            lap_analysis = analyze_laps(laps_raw, drivers_map)
            ingest_lap_session(analysis, drivers_map, meeting_data, sess, lap_analysis)

    data["meetings"].append(meeting_data)
    data["generated"] = datetime.utcnow().isoformat()

    with open(DATA_PATH, "w") as f:
        json.dump(data, f, indent=2, default=str)
    print(f"Patched Monaco weekend into {DATA_PATH}", file=sys.stderr)


if __name__ == "__main__":
    main()
