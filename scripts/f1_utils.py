"""Shared helpers for FastF1 season ingest and predictions."""

import json
import random
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TEAM_COLORS = {
    "McLaren": "#FF8000",
    "Mercedes": "#27F4D2",
    "Ferrari": "#E8002D",
    "Red Bull Racing": "#3671C6",
    "Williams": "#64C4FF",
    "Racing Bulls": "#6692FF",
    "Aston Martin": "#229971",
    "Alpine": "#FF87BC",
    "Haas F1 Team": "#B6BABD",
    "Audi": "#52E252",
    "Cadillac": "#909090",
    "Kick Sauber": "#52E252",
    "Haas": "#B6BABD",
}

RECENCY_DECAY = 1.65


def weighted_avg(pairs):
    if not pairs:
        return None
    total_w = sum(w for _, w in pairs)
    if total_w == 0:
        return None
    return sum(v * w for v, w in pairs) / total_w


def lap_seconds(lap_time):
    if lap_time is None:
        return None
    try:
        if hasattr(lap_time, "total_seconds"):
            sec = lap_time.total_seconds()
        else:
            sec = float(lap_time)
    except (TypeError, ValueError, AttributeError):
        return None
    if sec != sec or sec <= 0:  # NaN or invalid
        return None
    return sec


def team_color(team_name):
    for key, color in TEAM_COLORS.items():
        if key.lower() in (team_name or "").lower():
            return color
    return "#FFFFFF"


def monte_carlo_win_probabilities(scores, n_sims=15000, sigma=1.0, seed=42):
    """Convert model scores (lower = better) into win probabilities via simulation."""
    if not scores:
        return {}
    rng = random.Random(seed)
    ids = list(scores.keys())
    wins = {driver_id: 0 for driver_id in ids}
    for _ in range(n_sims):
        ranked = sorted(
            ((driver_id, scores[driver_id] + rng.gauss(0, sigma)) for driver_id in ids),
            key=lambda item: item[1],
        )
        wins[ranked[0][0]] += 1
    return {driver_id: wins[driver_id] / n_sims for driver_id in ids}


def score_sigma_from_position_deltas(deltas, per_position=0.82):
    """Map grid-to-finish position deltas to model-score noise."""
    clean = [d for d in deltas if d is not None and d == d]
    if len(clean) < 4:
        return 1.0
    return max(0.6, statistics.stdev(clean) * per_position)


def enable_fastf1_cache():
    import fastf1

    cache = ROOT / "data" / "fastf1_cache"
    cache.mkdir(parents=True, exist_ok=True)
    fastf1.Cache.enable_cache(str(cache))
    return fastf1
