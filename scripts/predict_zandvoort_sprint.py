#!/usr/bin/env python3
"""Predict Dutch GP (Zandvoort) Sprint race from season data through Sprint Qualifying."""

import json
import statistics
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys_path = ROOT / "scripts"
import sys

sys.path.insert(0, str(sys_path))

from f1_utils import (  # noqa: E402
    RECENCY_DECAY,
    monte_carlo_win_probabilities,
    score_sigma_from_position_deltas,
    team_color,
    weighted_avg,
)

SEASON_PATH = ROOT / "data" / "season_2026.json"
OUT_PATH = ROOT / "data" / "zandvoort_sprint_predictions.json"

ZANDVOORT_ROUND = 12
SPRINT_SESSION = "Sprint"
SQ_SESSION = "Sprint Qualifying"
FP1_SESSION = "FP1"
MONTE_CARLO_SIMS = 15000

# 2026 sprint rounds (round, name) in chronological order
SPRINT_ROUNDS = [
    (2, "Chinese Grand Prix"),
    (4, "Miami Grand Prix"),
    (5, "Canadian Grand Prix"),
    (9, "British Grand Prix"),
]

GRID_WEIGHT = 0.82
SPRINT_PACE_WEIGHT = 0.12
FP1_WEIGHT = 0.06


def load_season():
    with open(SEASON_PATH) as f:
        return json.load(f)


def meeting_by_round(season, rnd):
    for m in season["meetings"]:
        if m["round"] == rnd:
            return m
    return None


def session_by_name(meeting, name):
    for s in meeting.get("sessions", []):
        if s["name"] == name:
            return s
    return None


def driver_info(season, driver_number):
    d = season["drivers"].get(str(driver_number), {})
    return {
        "number": int(driver_number),
        "acronym": d.get("acronym", str(driver_number)),
        "full_name": d.get("full_name", ""),
        "team": d.get("team", "Unknown"),
        "color": team_color(d.get("team")),
    }


def recency_weight(index, total):
    """index 0 = oldest sprint, total-1 = most recent."""
    age = (total - 1) - index
    return RECENCY_DECAY ** age


def sprint_pace_scores(season):
    """Lower score = faster sprint race pace (gap to winner's mean lap)."""
    driver_laps = defaultdict(list)

    for idx, (rnd, _) in enumerate(SPRINT_ROUNDS):
        meeting = meeting_by_round(season, rnd)
        if not meeting:
            continue
        sprint = session_by_name(meeting, SPRINT_SESSION)
        if not sprint:
            continue
        w = recency_weight(idx, len(SPRINT_ROUNDS))
        for dn, stats in sprint.get("laps", {}).items():
            driver_laps[dn].append((stats["mean"], w))

    scores = {}
    for dn, pairs in driver_laps.items():
        avg = weighted_avg(pairs)
        if avg is not None:
            scores[dn] = avg

    if not scores:
        return {}

    best = min(scores.values())
    return {dn: s - best for dn, s in scores.items()}


def sprint_finish_scores(season):
    """Lower = better avg sprint finish position (recency weighted)."""
    driver_finishes = defaultdict(list)

    for idx, (rnd, _) in enumerate(SPRINT_ROUNDS):
        meeting = meeting_by_round(season, rnd)
        if not meeting:
            continue
        sprint = session_by_name(meeting, SPRINT_SESSION)
        if not sprint or not sprint.get("results"):
            continue
        w = recency_weight(idx, len(SPRINT_ROUNDS))
        for row in sprint["results"]:
            pos = row["position"]
            if row.get("dnf"):
                pos = 18
            driver_finishes[str(row["driver_number"])].append((pos, w))

    return {dn: weighted_avg(pairs) for dn, pairs in driver_finishes.items() if weighted_avg(pairs) is not None}


def fp1_pace_scores(season, rnd=ZANDVOORT_ROUND):
    meeting = meeting_by_round(season, rnd)
    if not meeting:
        return {}
    fp1 = session_by_name(meeting, FP1_SESSION)
    if not fp1:
        return {}
    bests = {dn: stats["best"] for dn, stats in fp1.get("laps", {}).items()}
    if not bests:
        return {}
    pole = min(bests.values())
    return {dn: t - pole for dn, t in bests.items()}


def sq_grid(season, rnd=ZANDVOORT_ROUND):
    meeting = meeting_by_round(season, rnd)
    sq = session_by_name(meeting, SQ_SESSION) if meeting else None
    if not sq or not sq.get("results"):
        return []
    grid = sorted(sq["results"], key=lambda r: r["position"])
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
            "sq_lap_time": row.get("best_lap_time"),
            "sq_gap_to_pole": gap,
        })
    return out


def sprint_grid_finish_deltas(season):
    """Grid minus finish position from prior 2026 sprints (positive = gained places)."""
    deltas = []
    for rnd, _ in SPRINT_ROUNDS:
        meeting = meeting_by_round(season, rnd)
        if not meeting:
            continue
        sq = session_by_name(meeting, SQ_SESSION)
        sprint = session_by_name(meeting, SPRINT_SESSION)
        if not sq or not sprint:
            continue
        grid = {str(r["driver_number"]): r["position"] for r in sq.get("results", [])}
        for row in sprint.get("results", []):
            dn = str(row["driver_number"])
            if dn in grid:
                deltas.append(grid[dn] - row["position"])
    return deltas


def normalize_map(values, default=0.5):
    clean = {k: v for k, v in values.items() if v is not None and v == v}
    if not clean:
        return {k: default for k in values}
    vmin, vmax = min(clean.values()), max(clean.values())
    span = vmax - vmin
    if span < 1e-6:
        return {k: 0.0 for k in values}
    return {k: ((v - vmin) / span if v is not None and v == v else default) for k, v in values.items()}


def predict_sprint(season):
    grid = sq_grid(season)
    if not grid:
        raise SystemExit("No Sprint Qualifying grid found — run fetch_season.py first.")

    pace = sprint_pace_scores(season)
    finishes = sprint_finish_scores(season)
    fp1 = fp1_pace_scores(season)

    all_drivers = {str(g["number"]) for g in grid}
    pace_norm = normalize_map({d: pace.get(d, 0.5) for d in all_drivers})
    finish_norm = normalize_map({d: finishes.get(d, 10.0) for d in all_drivers})
    fp1_norm = normalize_map({d: fp1.get(d, 0.5) for d in all_drivers})

    # Combined pace score: 70% lap pace, 30% prior sprint finishes
    combined_pace = {}
    for d in all_drivers:
        combined_pace[d] = 0.7 * pace_norm.get(d, 0.5) + 0.3 * finish_norm.get(d, 0.5)

    scored = []
    for g in grid:
        d = str(g["number"])
        grid_score = g["grid_position"] - 1  # P1 -> 0
        pace_score = combined_pace.get(d, 0.5)
        fp1_score = fp1_norm.get(d, 0.5)
        total = (
            GRID_WEIGHT * grid_score
            + SPRINT_PACE_WEIGHT * pace_score * 10
            + FP1_WEIGHT * fp1_score * 10
        )
        scored.append({**g, "model_score": total, "sprint_pace_rank": pace_score})

    scored.sort(key=lambda x: x["model_score"])

    score_map = {str(row["number"]): row["model_score"] for row in scored}
    sigma = score_sigma_from_position_deltas(sprint_grid_finish_deltas(season), GRID_WEIGHT)
    win_probs = monte_carlo_win_probabilities(
        score_map, n_sims=MONTE_CARLO_SIMS, sigma=sigma
    )

    # Estimate winner lap time from SQ pole + sprint offset (~+0.8s vs quali over 19 laps)
    pole_sq = grid[0].get("sq_lap_time") or 71.5
    winner_mean_lap = pole_sq + 0.85

    predictions = []
    for i, row in enumerate(scored, 1):
        gap_per_lap = (row["model_score"] - scored[0]["model_score"]) * 0.04
        mean_lap = winner_mean_lap + gap_per_lap
        predictions.append({
            "predicted_position": i,
            "driver_number": row["number"],
            "acronym": row["acronym"],
            "full_name": row["full_name"],
            "team": row["team"],
            "team_color": row["color"],
            "grid_position": row["grid_position"],
            "sq_lap_time": row.get("sq_lap_time"),
            "sq_gap_to_pole": row.get("sq_gap_to_pole"),
            "predicted_mean_lap": round(mean_lap, 3),
            "predicted_race_time": round(mean_lap * 19, 3),
            "model_score": round(row["model_score"], 4),
            "win_probability": round(win_probs.get(str(row["number"]), 0.0), 4),
        })

    win_probabilities = sorted(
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

    return {
        "generated": datetime.utcnow().isoformat(),
        "event": "2026 Dutch Grand Prix — Sprint",
        "circuit": "Zandvoort",
        "data_through": "Sprint Qualifying",
        "model": {
            "grid_weight": GRID_WEIGHT,
            "sprint_pace_weight": SPRINT_PACE_WEIGHT,
            "fp1_weight": FP1_WEIGHT,
            "sprint_history_rounds": [r[0] for r in SPRINT_ROUNDS],
            "win_probability_method": "monte_carlo",
            "monte_carlo_simulations": MONTE_CARLO_SIMS,
            "score_sigma": round(sigma, 3),
        },
        "sprint_qualifying_grid": [
            {
                "position": g["grid_position"],
                "acronym": g["acronym"],
                "team": g["team"],
                "lap_time": g.get("sq_lap_time"),
                "gap_to_pole": g.get("sq_gap_to_pole"),
            }
            for g in grid
        ],
        "predictions": predictions,
        "win_probabilities": win_probabilities,
    }


def main():
    if not SEASON_PATH.exists():
        raise SystemExit(f"Missing {SEASON_PATH} — run fetch_season.py first.")
    season = load_season()
    result = predict_sprint(season)
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_PATH, "w") as f:
        json.dump(result, f, indent=2)

    print(f"Dutch GP Sprint prediction (through {result['data_through']})")
    print(f"{'Pos':>4} {'Driver':<6} {'Team':<22} {'Grid':>4} {'Win%':>6} {'Est lap':>8}")
    print("-" * 60)
    for p in result["predictions"][:10]:
        print(
            f"{p['predicted_position']:>4} {p['acronym']:<6} {p['team'][:22]:<22} "
            f"P{p['grid_position']:<3} {p['win_probability'] * 100:>5.1f}% "
            f"{p['predicted_mean_lap']:>8.3f}s"
        )
    print(f"\nWrote {OUT_PATH}")


if __name__ == "__main__":
    main()
