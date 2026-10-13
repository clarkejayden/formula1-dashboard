"""Driver form: recency-weighted, shrunk toward the season average, in finishing-position units."""

import json
import statistics
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PARAMS_PATH = ROOT / "data" / "form_params.json"

COMPONENT_WEIGHTS = {"finish": 0.40, "quali": 0.35, "pace": 0.25}
DNF_PENALTY = 3
# Prior strength (in events) pulling a driver's season mean toward the field prior
SEASON_PRIOR_EVENTS = 2
PACE_MIN_LAP_SHARE = 0.5

DEFAULT_PARAMS = {
    "half_life": 2.0,
    "shrink_k": 2.0,
    "grid_alpha": 0.85,
    "sigma_pre_weekend": 4.0,
    "sigma_weekend": 2.5,
}

SESSIONS_FOR_TARGET = {
    "Race": {"finish": "Race", "quali": "Qualifying", "pace": "Race"},
    "Sprint": {"finish": "Sprint", "quali": "Sprint Qualifying", "pace": "Sprint"},
}


def load_params():
    params = dict(DEFAULT_PARAMS)
    if PARAMS_PATH.exists():
        with open(PARAMS_PATH) as f:
            params.update({k: v for k, v in json.load(f).items() if k in DEFAULT_PARAMS})
    return params


def _session(meeting, name):
    for s in meeting.get("sessions", []):
        if s["name"] == name:
            return s
    return None


def _finish_events(sess):
    """Classified positions; DNFs marked for softening, non-starters dropped."""
    out = {}
    for row in sess.get("results", []):
        status = str(row.get("status", ""))
        if status.lower().startswith("did not start"):
            continue
        out[str(row["driver_number"])] = (row["position"], bool(row.get("dnf")))
    return out


def _quali_events(sess):
    return {str(r["driver_number"]): (r["position"], False) for r in sess.get("results", [])}


def _pace_events(sess):
    """Rank of mean lap among drivers who completed a meaningful share of laps."""
    laps = sess.get("laps", {})
    if not laps:
        return {}
    max_laps = max(s.get("lap_count", 0) for s in laps.values())
    eligible = [
        (dn, s["mean"])
        for dn, s in laps.items()
        if s.get("lap_count", 0) >= PACE_MIN_LAP_SHARE * max_laps and s.get("mean") == s.get("mean")
    ]
    eligible.sort(key=lambda x: x[1])
    return {dn: (i, False) for i, (dn, _) in enumerate(eligible, 1)}


EXTRACTORS = {"finish": _finish_events, "quali": _quali_events, "pace": _pace_events}


def collect_events(season, before_round, target_session="Race"):
    """{component: {driver: [(round, value, is_dnf), ...]}} from meetings before `before_round`."""
    names = SESSIONS_FOR_TARGET.get(target_session, SESSIONS_FOR_TARGET["Race"])
    events = {c: defaultdict(list) for c in names}
    for m in season.get("meetings", []):
        if m["round"] >= before_round:
            continue
        for comp, sess_name in names.items():
            sess = _session(m, sess_name)
            if not sess:
                continue
            for dn, (val, dnf) in EXTRACTORS[comp](sess).items():
                events[comp][dn].append((m["round"], val, dnf))
    return events


def _soften_dnfs(entries, field_size):
    classified = [v for _, v, dnf in entries if not dnf]
    base = statistics.median(classified) if classified else field_size * 0.6
    cap = min(field_size, base + DNF_PENALTY)
    return [(rnd, min(v, cap) if dnf else v) for rnd, v, dnf in entries]


def _component_form(entries, before_round, half_life, shrink_k, prior):
    if not entries:
        return prior
    values = [v for _, v in entries]
    n = len(values)
    season_mean = (sum(values) + SEASON_PRIOR_EVENTS * prior) / (n + SEASON_PRIOR_EVENTS)
    if half_life is None or half_life == float("inf"):
        return season_mean
    weights = [2 ** (-((before_round - 1) - rnd) / half_life) for rnd, _ in entries]
    total = sum(weights)
    recent = sum(w * v for w, (_, v) in zip(weights, entries)) / total
    n_eff = total ** 2 / sum(w * w for w in weights)
    lam = n_eff / (n_eff + shrink_k)
    return lam * recent + (1 - lam) * season_mean


def driver_form(season, before_round, drivers, target_session="Race", half_life=None, shrink_k=None, events=None):
    """Expected finishing-position-like score per driver (lower = better)."""
    params = load_params()
    if half_life is None:
        half_life = params["half_life"] if params["half_life"] is not None else float("inf")
    shrink_k = params["shrink_k"] if shrink_k is None else shrink_k
    events = events or collect_events(season, before_round, target_session)

    field_size = max(len(drivers), 1)
    prior = (field_size + 1) / 2 + DNF_PENALTY

    out = {}
    for d in drivers:
        total_w, acc = 0.0, 0.0
        for comp, cw in COMPONENT_WEIGHTS.items():
            entries = events.get(comp, {}).get(d, [])
            if comp == "finish":
                entries = _soften_dnfs(entries, field_size)
            else:
                entries = [(rnd, v) for rnd, v, _ in entries]
            acc += cw * _component_form(entries, before_round, half_life, shrink_k, prior)
            total_w += cw
        out[d] = acc / total_w
    return out
