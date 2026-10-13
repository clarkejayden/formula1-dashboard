#!/usr/bin/env python3
"""Build calendar-wide race/sprint predictions with win probabilities."""

import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from f1_utils import monte_carlo_win_probabilities, team_color  # noqa: E402
from form_model import COMPONENT_WEIGHTS, driver_form, load_params  # noqa: E402

SEASON_PATH = ROOT / "data" / "season_2026.json"

MONTE_CARLO_SIMS = 15000
SPRINT_LAPS = 19
RACE_LAPS_DEFAULT = 57

SPRINT_CONFIG = {
    "grid_session": "Sprint Qualifying",
    "target_session": "Sprint",
    "fp_session": "FP1",
    "lap_offset": 0.85,
    "laps": SPRINT_LAPS,
    "gap_per_score": 0.04,
}

RACE_CONFIG = {
    "grid_session": "Qualifying",
    "target_session": "Race",
    "fp_session": "FP3",
    "lap_offset": 2.2,
    "laps": RACE_LAPS_DEFAULT,
    "gap_per_score": 0.035,
}


def load_season(path=SEASON_PATH):
    with open(path) as f:
        return json.load(f)


def meeting_by_round(season, rnd):
    for m in season.get("meetings", []):
        if m["round"] == rnd:
            return m
    return None


def session_by_name(meeting, name):
    if not meeting:
        return None
    for s in meeting.get("sessions", []):
        if s["name"] == name:
            return s
    return None


def session_names(meeting):
    if not meeting:
        return set()
    return {s["name"] for s in meeting.get("sessions", [])}


def is_sprint_weekend(meeting, schedule_row=None):
    fmt = (meeting or {}).get("format") or (schedule_row or {}).get("format") or ""
    return "sprint" in str(fmt).lower()


def driver_info(season, driver_number):
    d = season["drivers"].get(str(driver_number), {})
    return {
        "number": int(driver_number),
        "acronym": d.get("acronym", str(driver_number)),
        "full_name": d.get("full_name", ""),
        "team": d.get("team", "Unknown"),
        "color": team_color(d.get("team")),
    }


def grid_from_session(season, meeting, grid_session_name):
    sess = session_by_name(meeting, grid_session_name)
    if not sess:
        return []
    grid = []
    if sess.get("results"):
        grid = sorted(sess["results"], key=lambda r: r["position"])
    if not grid and sess.get("laps"):
        # Fallback: derive order from best lap when results table is empty
        ranked = sorted(
            sess["laps"].items(),
            key=lambda item: item[1].get("best") if item[1].get("best") == item[1].get("best") else 1e9,
        )
        grid = [
            {"driver_number": int(dn), "position": i, "best_lap_time": stats.get("best")}
            for i, (dn, stats) in enumerate(ranked, 1)
            if stats.get("best") is not None and stats.get("best") == stats.get("best")
        ]

    if not grid:
        return []

    pole_time = grid[0].get("best_lap_time")
    out = []
    for row in grid:
        info = driver_info(season, row["driver_number"])
        gap = None
        if pole_time and row.get("best_lap_time"):
            gap = row["best_lap_time"] - pole_time
        out.append({
            **info,
            "grid_position": row["position"],
            "grid_lap_time": row.get("best_lap_time"),
            "grid_gap_to_pole": gap,
        })
    return out


def grid_from_practice(season, meeting, fp_session_name):
    fp = session_by_name(meeting, fp_session_name)
    if not fp:
        fp = session_by_name(meeting, "FP1")
    if not fp or not fp.get("laps"):
        return []
    ranked = sorted(
        fp["laps"].items(),
        key=lambda item: item[1].get("best") if item[1].get("best") == item[1].get("best") else 1e9,
    )
    if not ranked:
        return []
    pole_time = ranked[0][1].get("best")
    out = []
    for i, (dn, stats) in enumerate(ranked, 1):
        best = stats.get("best")
        if best is None or best != best:
            continue
        info = driver_info(season, dn)
        out.append({
            **info,
            "grid_position": i,
            "grid_lap_time": best,
            "grid_gap_to_pole": (best - pole_time) if pole_time else None,
        })
    return out


def win_probabilities_list(predictions):
    return sorted(
        [
            {
                "acronym": p["acronym"],
                "full_name": p["full_name"],
                "team": p["team"],
                "team_color": p["team_color"],
                "grid_position": p["grid_position"],
                "predicted_position": p["predicted_position"],
                "win_probability": p["win_probability"],
                "win_percentage": round(p["win_probability"] * 100, 1),
            }
            for p in predictions
        ],
        key=lambda x: x["win_probability"],
        reverse=True,
    )


def observed_payload(season, meeting, target_session_name, grid_session_name):
    target = session_by_name(meeting, target_session_name)
    grid = grid_from_session(season, meeting, grid_session_name)
    grid_map = {g["number"]: g["grid_position"] for g in grid}
    results = sorted(target["results"], key=lambda r: r["position"])
    predictions = []
    for row in results:
        info = driver_info(season, row["driver_number"])
        win_prob = 1.0 if row["position"] == 1 else 0.0
        predictions.append({
            "predicted_position": row["position"],
            "driver_number": info["number"],
            "acronym": info["acronym"],
            "full_name": info["full_name"],
            "team": info["team"],
            "team_color": info["color"],
            "grid_position": grid_map.get(info["number"]),
            "win_probability": win_prob,
            "observed": True,
            "dnf": row.get("dnf", False),
        })
    return {
        "kind": "results",
        "session": target_session_name,
        "data_through": target_session_name,
        "predictions": predictions,
        "win_probabilities": win_probabilities_list(predictions),
    }


def active_drivers(season, before_round):
    """Current grid: drivers in Qualifying/Race at the latest prior meeting that has them."""
    prior = sorted(
        (m for m in season.get("meetings", []) if m["round"] < before_round),
        key=lambda m: m["round"],
        reverse=True,
    )
    for m in prior:
        seen = set()
        for name in ("Qualifying", "Race"):
            sess = session_by_name(m, name)
            for row in (sess or {}).get("results", []):
                seen.add(str(row["driver_number"]))
        if seen:
            return seen
    return set()


def predict_pre_weekend(season, rnd, cfg):
    """Forecast before any local session exists — prior weekends only."""
    target = cfg["target_session"]
    params = load_params()

    drivers = active_drivers(season, rnd)
    if len(drivers) < 5:
        return None

    form = driver_form(season, rnd, drivers, target)
    scored = [{**driver_info(season, d), "model_score": form[d]} for d in drivers]
    scored.sort(key=lambda x: x["model_score"])
    score_map = {str(row["number"]): row["model_score"] for row in scored}
    sigma = params["sigma_pre_weekend"]
    win_probs = monte_carlo_win_probabilities(
        score_map, n_sims=MONTE_CARLO_SIMS, sigma=sigma
    )

    last_rnd = max((m["round"] for m in season.get("meetings", []) if m["round"] < rnd), default=0)
    data_label = f"Season form through R{last_rnd} (pre-weekend)"

    predictions = []
    for i, row in enumerate(scored, 1):
        predictions.append({
            "predicted_position": i,
            "driver_number": row["number"],
            "acronym": row["acronym"],
            "full_name": row["full_name"],
            "team": row["team"],
            "team_color": row["color"],
            "grid_position": None,
            "predicted_mean_lap": None,
            "predicted_race_time": None,
            "model_score": round(row["model_score"], 4),
            "win_probability": round(win_probs.get(str(row["number"]), 0.0), 4),
            "observed": False,
        })

    return {
        "kind": "prediction",
        "prediction_mode": "pre_weekend",
        "session": target,
        "data_through": data_label,
        "predictions": predictions,
        "win_probabilities": win_probabilities_list(predictions),
        "model": {
            "pre_weekend": True,
            "form_weights": COMPONENT_WEIGHTS,
            "form_half_life": params["half_life"],
            "form_shrink_k": params["shrink_k"],
            "win_probability_method": "monte_carlo",
            "monte_carlo_simulations": MONTE_CARLO_SIMS,
            "score_sigma": round(sigma, 3),
        },
    }


def predict_from_grid(season, meeting, cfg, grid=None, data_through=None):
    if grid is None:
        grid = grid_from_session(season, meeting, cfg["grid_session"])
    if not grid:
        return None

    rnd = meeting["round"]
    params = load_params()
    alpha = params["grid_alpha"]
    form = driver_form(season, rnd, {str(g["number"]) for g in grid}, cfg["target_session"])

    scored = [
        {**g, "model_score": alpha * g["grid_position"] + (1 - alpha) * form[str(g["number"])]}
        for g in grid
    ]
    scored.sort(key=lambda x: x["model_score"])
    score_map = {str(row["number"]): row["model_score"] for row in scored}
    sigma = params["sigma_weekend"]
    win_probs = monte_carlo_win_probabilities(
        score_map, n_sims=MONTE_CARLO_SIMS, sigma=sigma
    )

    pole = grid[0].get("grid_lap_time") or 90.0
    winner_mean_lap = pole + cfg["lap_offset"]
    laps = cfg["laps"]

    predictions = []
    for i, row in enumerate(scored, 1):
        gap_per_lap = (row["model_score"] - scored[0]["model_score"]) * cfg["gap_per_score"]
        mean_lap = winner_mean_lap + gap_per_lap
        predictions.append({
            "predicted_position": i,
            "driver_number": row["number"],
            "acronym": row["acronym"],
            "full_name": row["full_name"],
            "team": row["team"],
            "team_color": row["color"],
            "grid_position": row["grid_position"],
            "grid_lap_time": row.get("grid_lap_time"),
            "grid_gap_to_pole": row.get("grid_gap_to_pole"),
            "predicted_mean_lap": round(mean_lap, 3),
            "predicted_race_time": round(mean_lap * laps, 3),
            "model_score": round(row["model_score"], 4),
            "win_probability": round(win_probs.get(str(row["number"]), 0.0), 4),
            "observed": False,
        })

    grid_label = data_through or (
        "Sprint Qualifying" if cfg["target_session"] == "Sprint" else "Qualifying"
    )
    return {
        "kind": "prediction",
        "prediction_mode": "grid",
        "session": cfg["target_session"],
        "data_through": grid_label,
        "predictions": predictions,
        "win_probabilities": win_probabilities_list(predictions),
        "model": {
            "grid_weight": alpha,
            "form_weight": round(1 - alpha, 3),
            "form_half_life": params["half_life"],
            "form_shrink_k": params["shrink_k"],
            "win_probability_method": "monte_carlo",
            "monte_carlo_simulations": MONTE_CARLO_SIMS,
            "score_sigma": round(sigma, 3),
        },
    }


def session_views(season, meeting, schedule_row):
    """Return available sprint/race views for a meeting."""
    rnd = schedule_row["round"]
    views = {}
    sprint_fmt = is_sprint_weekend(meeting, schedule_row)

    if meeting:
        names = session_names(meeting)

        if sprint_fmt:
            if "Sprint" in names and session_by_name(meeting, "Sprint").get("results"):
                views["sprint"] = observed_payload(
                    season, meeting, "Sprint", "Sprint Qualifying"
                )
            else:
                sq_grid = grid_from_session(season, meeting, "Sprint Qualifying")
                if sq_grid:
                    pred = predict_from_grid(season, meeting, SPRINT_CONFIG, grid=sq_grid)
                    if pred:
                        views["sprint"] = pred
                elif "FP1" in names:
                    fp_grid = grid_from_practice(season, meeting, "FP1")
                    if fp_grid:
                        pred = predict_from_grid(
                            season,
                            meeting,
                            SPRINT_CONFIG,
                            grid=fp_grid,
                            data_through="FP1 (provisional grid)",
                        )
                        if pred:
                            views["sprint"] = pred

        if "Race" in names and session_by_name(meeting, "Race").get("results"):
            views["race"] = observed_payload(season, meeting, "Race", "Qualifying")
        else:
            quali_grid = grid_from_session(season, meeting, "Qualifying")
            if quali_grid:
                pred = predict_from_grid(season, meeting, RACE_CONFIG, grid=quali_grid)
                if pred:
                    views["race"] = pred
            elif "FP3" in names or "FP1" in names:
                fp_grid = grid_from_practice(season, meeting, RACE_CONFIG["fp_session"])
                if fp_grid:
                    pred = predict_from_grid(
                        season,
                        meeting,
                        RACE_CONFIG,
                        grid=fp_grid,
                        data_through=f"{RACE_CONFIG['fp_session']} (provisional grid)",
                    )
                    if pred:
                        views["race"] = pred

    if sprint_fmt and "sprint" not in views:
        pre = predict_pre_weekend(season, rnd, SPRINT_CONFIG)
        if pre:
            views["sprint"] = pre

    if "race" not in views:
        pre = predict_pre_weekend(season, rnd, RACE_CONFIG)
        if pre:
            views["race"] = pre

    return views


def default_session(views, sprint_fmt):
    if "race" in views and views["race"]["kind"] == "prediction":
        return "race"
    if "sprint" in views and views["sprint"]["kind"] == "prediction":
        return "sprint"
    if "race" in views:
        return "race"
    if "sprint" in views:
        return "sprint"
    return None


def build_calendar_entry(season, schedule_row):
    rnd = schedule_row["round"]
    meeting = meeting_by_round(season, rnd)
    sprint_fmt = is_sprint_weekend(meeting, schedule_row)
    views = session_views(season, meeting, schedule_row)
    ds = default_session(views, sprint_fmt)

    pre_weekend_only = bool(views) and all(
        views[k].get("prediction_mode") == "pre_weekend" for k in views
    )

    status = "upcoming"
    if meeting:
        if "Race" in session_names(meeting) and session_by_name(meeting, "Race").get("results"):
            status = "completed"
        elif views and not pre_weekend_only:
            status = "active"
        elif views:
            status = "forecast"
        else:
            status = "partial"
    elif views:
        status = "forecast"

    return {
        "round": rnd,
        "name": schedule_row["name"],
        "location": schedule_row.get("location"),
        "format": schedule_row.get("format"),
        "event_date": schedule_row.get("event_date"),
        "is_sprint_weekend": sprint_fmt,
        "has_data": meeting is not None and not pre_weekend_only,
        "status": status,
        "pre_weekend_forecast": pre_weekend_only,
        "available_sessions": list(views.keys()),
        "default_session": ds,
        "sessions": views,
    }


def build_dashboard(season):
    schedule = season.get("schedule") or []
    if not schedule:
        try:
            from f1_utils import enable_fastf1_cache
            from fetch_season import schedule_entries

            fastf1 = enable_fastf1_cache()
            schedule = schedule_entries(fastf1.get_event_schedule(2026))
        except Exception:
            schedule = [
                {
                    "round": m["round"],
                    "name": m["name"],
                    "location": m.get("location"),
                    "format": m.get("format"),
                }
                for m in season.get("meetings", [])
            ]

    calendar = [build_calendar_entry(season, row) for row in schedule]
    schedule_map = {row["round"]: row for row in schedule}

    try:
        from fetch_season import frontier_round

        front_rnd = frontier_round(season, schedule_map)
    except Exception:
        front_rnd = None

    active = None
    if front_rnd is not None:
        front_entry = next((c for c in calendar if c["round"] == front_rnd), None)
        if front_entry and front_entry.get("available_sessions"):
            has_pred = any(
                front_entry["sessions"].get(k, {}).get("kind") == "prediction"
                for k in front_entry["available_sessions"]
            )
            if has_pred:
                active = front_entry

    if not active:
        active = next(
            (
                c
                for c in calendar
                if c["status"] in ("active", "forecast")
                and any(
                    c["sessions"].get(k, {}).get("kind") == "prediction"
                    for k in c.get("available_sessions", [])
                )
            ),
            None,
        )
    if not active:
        active = next((c for c in reversed(calendar) if c["available_sessions"]), None)
    if not active and calendar:
        active = calendar[0]

    return {
        "generated": datetime.utcnow().isoformat(),
        "season": 2026,
        "season_fetched": season.get("generated"),
        "calendar": calendar,
        "default_round": active["round"] if active else (calendar[0]["round"] if calendar else 1),
        "default_session": active["default_session"] if active else "race",
        "frontier_round": front_rnd,
    }


def get_round_payload(dashboard, round_num, session_key=None):
    entry = next((c for c in dashboard["calendar"] if c["round"] == round_num), None)
    if not entry:
        return None
    sk = session_key or entry.get("default_session")
    if not sk or sk not in entry.get("sessions", {}):
        return {
            "round": entry["round"],
            "name": entry["name"],
            "location": entry.get("location"),
            "status": entry["status"],
            "available_sessions": entry.get("available_sessions", []),
            "pre_weekend_forecast": entry.get("pre_weekend_forecast", False),
            "message": "No prediction available yet for this event.",
        }
    sess = entry["sessions"][sk]
    return {
        "round": entry["round"],
        "name": entry["name"],
        "location": entry.get("location"),
        "is_sprint_weekend": entry["is_sprint_weekend"],
        "status": entry["status"],
        "available_sessions": entry.get("available_sessions", []),
        "pre_weekend_forecast": entry.get("pre_weekend_forecast", False),
        "session_key": sk,
        "event": f"{entry['name']} — {sess['session']}",
        "data_through": sess["data_through"],
        "kind": sess["kind"],
        "prediction_mode": sess.get("prediction_mode"),
        "predictions": sess["predictions"],
        "win_probabilities": sess["win_probabilities"],
        "model": sess.get("model"),
    }


def main():
    season = load_season()
    dash = build_dashboard(season)
    out = ROOT / "data" / "dashboard.json"
    with open(out, "w") as f:
        json.dump(dash, f, indent=2)
    print(f"Wrote {out} ({len(dash['calendar'])} events)")


if __name__ == "__main__":
    main()
