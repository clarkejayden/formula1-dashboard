#!/usr/bin/env python3
"""Build the Strategy & Sectors insights for each round of the 2026 calendar.

Inputs  : data/strategy/raw/round_NN.json       (scripts/fetch_strategy.py)
Output  : data/strategy/insights/round_NN.json

Each round is modelled as it stood before its race: its own practice,
qualifying and sprint sessions, plus the races of the rounds before it. The
round's own Grand Prix is never used.

Three models:
  1. Qualifying sectors - sector times predicted from the sessions before
     qualifying, compared with what was actually set, plus each driver's ideal lap.
  2. Tyre degradation   - seconds lost per lap of tyre age, per compound.
  3. Race strategy      - best stint plans per team under five weather scenarios.

Everything that is assumed rather than measured is a named constant below and
is repeated in the output under "assumptions".

Usage:
  python3 scripts/build_insights.py            # every fetched round
  python3 scripts/build_insights.py --round 6  # one round
"""

import argparse
import json
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from itertools import product
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "data" / "strategy" / "raw"
OUT_DIR = ROOT / "data" / "strategy" / "insights"

SECTORS = ("s1", "s2", "s3")
LEADUP = ["Practice 1", "Practice 2", "Practice 3", "Sprint Qualifying"]  # sessions before qualifying
SESSION_LABEL = {"Practice 1": "FP1", "Practice 2": "FP2", "Practice 3": "FP3",
                 "Sprint Qualifying": "Sprint Quali", "Sprint": "Sprint", "Qualifying": "Quali"}

# ---- per-circuit facts and assumptions, keyed by OpenF1 location -----------
# laps: scheduled race distance. pit_loss: typical seconds lost by a green-flag
# stop (approximate; omitted = estimated from this season's pit-lane times).
# deg_scale: tyre wear relative to an average circuit.
CIRCUITS = {
    "Melbourne": {"laps": 58, "pit_loss": 20.0},
    "Shanghai": {"laps": 56, "pit_loss": 23.0},
    "Suzuka": {"laps": 53, "pit_loss": 22.0},
    "Miami Gardens": {"laps": 57, "pit_loss": 20.0},
    "Montréal": {"laps": 70, "pit_loss": 18.5},
    "Monte Carlo": {"laps": 78, "pit_loss": 20.0, "deg_scale": 0.6, "track_position": True},
    "Barcelona": {"laps": 66, "pit_loss": 22.0},
    "Spielberg": {"laps": 71, "pit_loss": 20.0},
    "Silverstone": {"laps": 52, "pit_loss": 20.5},
    "Spa-Francorchamps": {"laps": 44, "pit_loss": 18.5},
    "Budapest": {"laps": 70, "pit_loss": 20.5, "track_position": True},
    "Zandvoort": {"laps": 72, "pit_loss": 21.0, "track_position": True},
    "Monza": {"laps": 53, "pit_loss": 23.5},
    "Madrid": {"laps": 57},
    "Baku": {"laps": 51, "pit_loss": 20.0},
    "Kuala Lumpur": {"laps": 56},
    "Marina Bay": {"laps": 62, "pit_loss": 28.0, "track_position": True},
    "Austin": {"laps": 56, "pit_loss": 21.0},
    "Mexico City": {"laps": 71, "pit_loss": 22.0},
    "São Paulo": {"laps": 71, "pit_loss": 21.0},
    "Las Vegas": {"laps": 50, "pit_loss": 20.0},
    "Lusail": {"laps": 57, "pit_loss": 26.0},
    "Yas Marina": {"laps": 58, "pit_loss": 21.0},
}
DEFAULT_RACE_LAPS = 57

# ---- model assumptions (not measured) --------------------------------------
PRIOR_RACES = 6                  # how many earlier races feed the tyre model
LEADUP_RECENCY = 1.65            # weight growth per session; the latest counts most
DEFAULT_TRACK_EVOLUTION = 0.985  # quali/last-session fastest-time ratio if it can't be measured
DEFAULT_GAP_SHRINK = 0.7         # quali/last-session field-spread ratio if it can't be measured
FUEL_GAIN_OVER_RACE = 2.7        # s/lap a car gains from full to empty tanks
DEG_TEMP_SENSITIVITY = 0.02      # +2% degradation per degree C of track temperature
DEFAULT_POOLED_DEG = 0.035       # s/lap for a medium when no earlier race exists
WEEKEND_RUN_PRIOR_WEIGHT = 10    # this weekend's long runs are noisy: blend them with the
                                 # earlier-race rate as if it were this many extra runs
DEG_RANGE = (0.008, 0.12)        # plausible s/lap; estimates are clipped to it
WEEKEND_RUN_CAP = 0.15           # a single long run steeper than this is treated as this
DEFAULT_PIT_LOSS = 22.0
COMPOUND_DEG_RATIO = {"SOFT": 1.5, "MEDIUM": 1.0, "HARD": 0.7}  # wear rate vs the medium
LIFE_PERCENTILE = 0.9            # tyre life = this percentile of recent race stint lengths
DEFAULT_LIFE_SHARE = {"SOFT": 0.45, "MEDIUM": 0.6, "HARD": 0.8}  # share of race distance
CLIFF_PENALTY = 0.02             # s/lap^2 beyond the tyre's life
RACE_OFFSET_FACTOR = 0.5         # compound gaps in race trim vs single-lap practice gaps
MIN_STINT_LAPS = 6
WARMUP_PENALTY = {"SOFT": 0.3, "MEDIUM": 0.7, "HARD": 1.2, "INTERMEDIATE": 0.5}
DEFAULT_OFFSET = {"SOFT": 0.0, "MEDIUM": 0.55, "HARD": 1.0}    # single-lap pace vs a new soft
INTER_WET_LIFE_SHARE = 0.65      # share of the race an intermediate lasts on a wet track
INTER_WET_OFFSET = 9.0           # inters on a wet track vs a new soft in the dry
INTER_DEG_WET = 0.02
INTER_DRY_OVERHEAT = 0.35        # s/lap growth of an inter on a dry line
INTER_DRY_BASE = 3.0             # s/lap an inter gives away once the line is dry
SLICK_ON_WET_PENALTY = 12.0      # s/lap for a slick before the track is ready
DAMP_DRY_SHARE = 0.23            # "damp start" scenario: slicks work after this share of the race
DRY_COMPOUNDS = ("SOFT", "MEDIUM", "HARD")
COMPOUND_LETTER = {"SOFT": "S", "MEDIUM": "M", "HARD": "H", "INTERMEDIATE": "I"}


def raw_path(rnd):
    return RAW_DIR / f"round_{rnd:02d}.json"


def out_path(rnd):
    return OUT_DIR / f"round_{rnd:02d}.json"


def load_raws():
    raws = {}
    for path in sorted(RAW_DIR.glob("round_*.json")):
        with open(path) as f:
            raw = json.load(f)
        raw["drivers"] = {int(k): v for k, v in raw["drivers"].items()}
        raws[raw["round"]] = raw
    return raws


def median(values, default=None):
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else default


def r3(x):
    return None if x is None else round(x, 3)


def clip(x, lo, hi):
    return max(lo, min(hi, x))


def session(raw, name):
    return next((s for s in raw["sessions"] if s["session"] == name), None)


def race_laps_for(raw):
    circuit = CIRCUITS.get(raw.get("location"), {})
    if circuit.get("laps"):
        return circuit["laps"]
    race = session(raw, "Race")
    if race and race["total_laps"] > 20:
        return race["total_laps"]
    return DEFAULT_RACE_LAPS


# ---------------------------------------------------------------------------
# 1. Qualifying sectors
# ---------------------------------------------------------------------------

def session_bests(sess):
    """Per driver: best lap and best s1/s2/s3 in one session."""
    out = defaultdict(lambda: {"lap": None, "s1": None, "s2": None, "s3": None})
    for st in sess["stints"]:
        d = out[st["driver_number"]]
        for _n, _age, lap, s1, s2, s3 in st["laps"]:
            for key, val in (("lap", lap), ("s1", s1), ("s2", s2), ("s3", s3)):
                if val and (d[key] is None or val < d[key]):
                    d[key] = val
    return dict(out)


def is_wet(sess):
    """True when most of a session's laps were set on intermediates or wets."""
    wet = total = 0
    for st in sess["stints"]:
        total += len(st["laps"])
        if st.get("compound") in ("INTERMEDIATE", "WET"):
            wet += len(st["laps"])
    return total > 0 and wet / total > 0.5


def leadup_sessions(raw):
    """Sessions before qualifying; wet ones are dropped unless nothing else ran."""
    lead = [s for s in raw["sessions"] if s["session"] in LEADUP and s["stints"]]
    dry = [s for s in lead if not is_wet(s)]
    return dry or lead


def learn_leadup_to_quali(prior, last_name):
    """On earlier weekends with the same final session before qualifying, measure
    how much the fastest time drops and how much the field spread closes up."""
    evo, shrink, used = [], [], []
    for raw in prior:
        lead, quali = leadup_sessions(raw), session(raw, "Qualifying")
        if not lead or not quali or lead[-1]["session"] != last_name or is_wet(quali):
            continue
        a = {d: b["lap"] for d, b in session_bests(lead[-1]).items() if b["lap"]}
        q = {d: b["lap"] for d, b in session_bests(quali).items() if b["lap"]}
        common = [d for d in a if d in q]
        if len(common) < 10:
            continue
        a_min, q_min = min(a[d] for d in common), min(q[d] for d in common)
        a_spread = statistics.median(a[d] - a_min for d in common)
        q_spread = statistics.median(q[d] - q_min for d in common)
        # skip weekends where one of the two sessions was wet
        if a_spread > 0 and 0.95 < q_min / a_min < 1.03:
            evo.append(q_min / a_min)
            shrink.append(q_spread / a_spread)
            used.append(raw["name"].replace(" Grand Prix", ""))
    # sprint qualifying is already a low-fuel, new-tyre session: expect no further gain
    like_quali = last_name == "Sprint Qualifying"
    return {
        "evolution": median(evo, 1.0 if like_quali else DEFAULT_TRACK_EVOLUTION),
        "shrink": clip(median(shrink, 1.0 if like_quali else DEFAULT_GAP_SHRINK), 0.3, 1.2),
        "meetings": used,
    }


def build_sectors(raw, prior):
    drivers = raw["drivers"]
    lead = leadup_sessions(raw)
    bests = {s["session"]: session_bests(s) for s in lead}
    names = [s["session"] for s in lead]
    quali_sess = session(raw, "Qualifying")
    quali = session_bests(quali_sess) if quali_sess else None
    wet_quali = bool(quali_sess and is_wet(quali_sess))
    learned = learn_leadup_to_quali(prior, names[-1]) if names else {
        "evolution": DEFAULT_TRACK_EVOLUTION, "shrink": DEFAULT_GAP_SHRINK, "meetings": []}

    # --- prediction from the sessions before qualifying ---
    pred = {}
    if names:
        fastest = {n: {k: min((b[k] for b in bests[n].values() if b[k]), default=None) for k in SECTORS}
                   for n in names}
        last = names[-1]
        if all(fastest[last][k] for k in SECTORS):
            base = {k: fastest[last][k] * learned["evolution"] for k in SECTORS}
            for dn in {dn for n in names for dn in bests[n]}:
                row = {}
                for k in SECTORS:
                    num = den = 0.0
                    for i, n in enumerate(names):
                        val = bests[n].get(dn, {}).get(k)
                        if val and fastest[n][k]:
                            w = LEADUP_RECENCY ** i
                            num += w * (val - fastest[n][k])
                            den += w
                    row[k] = base[k] + learned["shrink"] * num / den if den else None
                if all(row[k] for k in SECTORS):
                    row["lap"] = sum(row[k] for k in SECTORS)
                    pred[dn] = row

    # --- running order: qualifying classification, else predicted lap ---
    # (drivers who only ran an early practice session, e.g. reserves, are left out)
    if quali:
        entered = set(quali) | {r.get("driver_number") for r in quali_sess.get("results") or []}
    else:
        entered = set(bests[names[-1]]) if names else set()
    pred = {dn: p for dn, p in pred.items() if dn in entered}
    position = {}
    if quali_sess:
        for r in quali_sess.get("results") or []:
            # unclassified drivers come back as None or a status string
            if isinstance(r.get("position"), int) and r.get("driver_number") is not None:
                position[r["driver_number"]] = r["position"]
    order = sorted(position, key=position.get)
    rest = [dn for dn in set(pred) | set(quali or {}) if dn not in position]
    order += sorted(rest, key=lambda dn: pred[dn]["lap"] if dn in pred else 9e9)

    actual_fast = {}
    if quali:
        actual_fast = {k: min((b[k] for b in quali.values() if b[k]), default=None) for k in SECTORS}
    pred_fast = {k: min((p[k] for p in pred.values()), default=None) for k in SECTORS}

    rows, lap_err, sector_err = [], [], []
    for dn in order:
        info = drivers.get(dn, {})
        row = {
            "driver_number": dn,
            "acronym": info.get("acronym") or str(dn),
            "full_name": info.get("full_name") or "",
            "team": info.get("team") or "",
            "team_color": info.get("team_color") or "#888888",
            "position": position.get(dn),
            "predicted": None,
            "actual": None,
            "trend": {},
        }
        p = pred.get(dn)
        if p:
            row["predicted"] = {
                **{k: r3(p[k]) for k in SECTORS},
                "lap": r3(p["lap"]),
                "gaps": {k: r3(p[k] - pred_fast[k]) for k in SECTORS},
            }
        a = (quali or {}).get(dn)
        if a and all(a[k] for k in SECTORS) and all(actual_fast.get(k) for k in SECTORS):
            ideal = sum(a[k] for k in SECTORS)
            lap = a["lap"]
            row["actual"] = {
                **{k: r3(a[k]) for k in SECTORS},
                "lap": r3(lap),
                "ideal": r3(ideal),
                "left": r3(max(0.0, lap - ideal)) if lap else None,
                "gaps": {k: r3(a[k] - actual_fast[k]) for k in SECTORS},
            }
            if p and not wet_quali:   # a dry-track forecast says nothing about a wet session
                row["error"] = {k: r3(p[k] - a[k]) for k in SECTORS}
                row["error"]["lap"] = r3(p["lap"] - lap) if lap else None
                sector_err += [abs(p[k] - a[k]) for k in SECTORS]
                if lap:
                    lap_err.append(abs(p["lap"] - lap))
        for n in names + (["Qualifying"] if quali else []):
            b = (quali if n == "Qualifying" else bests[n]).get(dn)
            if b and all(b[k] for k in SECTORS):
                row["trend"][SESSION_LABEL[n]] = [r3(b[k]) for k in SECTORS]
        if row["predicted"] or row["actual"]:
            rows.append(row)

    for view in ("actual", "predicted"):
        for k in SECTORS:
            ranked = sorted((r for r in rows if r[view]), key=lambda r: r[view][k])
            for i, r in enumerate(ranked, 1):
                r[view].setdefault("ranks", {})[k] = i

    with_actual = [r for r in rows if r["actual"]]
    summary = {}
    if with_actual:
        summary["field_ideal_lap"] = r3(sum(actual_fast[k] for k in SECTORS))
        summary["sector_kings"] = {
            k: min(with_actual, key=lambda r: r["actual"][k])["acronym"] for k in SECTORS
        }
        timed = [r for r in with_actual if r["actual"]["lap"]]
        if timed:
            pole = min(timed, key=lambda r: r["actual"]["lap"])
            summary["pole"] = {"acronym": pole["acronym"], "lap": pole["actual"]["lap"]}
            most = max(timed, key=lambda r: r["actual"]["left"])
            summary["most_left"] = {"acronym": most["acronym"], "left": most["actual"]["left"]}
    elif rows:
        fastest_pred = min((r for r in rows if r["predicted"]), key=lambda r: r["predicted"]["lap"])
        summary["predicted_pole"] = {"acronym": fastest_pred["acronym"], "lap": fastest_pred["predicted"]["lap"]}
    if lap_err:
        summary["prediction_error"] = {
            "lap_mae": r3(statistics.mean(lap_err)),
            "sector_mae": r3(statistics.mean(sector_err)),
            "drivers": len(lap_err),
        }

    return {
        "has_qualifying": bool(with_actual),
        "wet_qualifying": wet_quali,
        "leadup_sessions": [SESSION_LABEL[n] for n in names],
        "method": {
            "track_evolution": round(learned["evolution"], 4),
            "gap_shrink": round(learned["shrink"], 3),
            "learned_from": learned["meetings"],
            "last_session": SESSION_LABEL[names[-1]] if names else None,
        },
        "summary": summary,
        "drivers": rows,
    }


# ---------------------------------------------------------------------------
# 2. Tyre degradation
# ---------------------------------------------------------------------------

def fit_slope(points):
    n = len(points)
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    den = sum((p[0] - mx) ** 2 for p in points)
    return sum((p[0] - mx) * (p[1] - my) for p in points) / den if den else None


def stint_deg(stint, racing, fuel_per_lap):
    """Fuel-corrected degradation (s per lap of tyre age) for one stint, or None."""
    pts = [(age, lap, n) for n, age, lap, *_ in stint["laps"] if lap and age is not None]
    if racing:
        pts = [p for p in pts if p[2] > 2]           # drop the start
        min_laps, band = 8, 1.04
    else:
        min_laps, band = 6, 1.03
    if len(pts) < min_laps:
        return None
    med = statistics.median(p[1] for p in pts)
    clean = [p for p in pts if med * 0.97 <= p[1] <= med * band]
    if len(clean) < min_laps or len(clean) < 0.6 * len(pts):
        return None  # not a steady run (push / cool-down laps, or neutralised)
    if max(p[0] for p in clean) - min(p[0] for p in clean) < min_laps - 1:
        return None
    slope = fit_slope([(p[0], p[1]) for p in clean])
    if slope is None:
        return None
    deg = slope + fuel_per_lap
    if not -0.05 <= deg <= 0.5:
        return None
    return {"deg": deg, "laps": len(clean)}


def build_tyres(raw, prior, race_laps):
    drivers = raw["drivers"]
    circuit = CIRCUITS.get(raw.get("location"), {})
    deg_scale = circuit.get("deg_scale", 1.0)

    # Earlier races: wear rate, stint lengths, team ranking.
    race_runs = defaultdict(list)      # compound -> [(team, deg)]
    shares = defaultdict(list)         # compound -> stint length as a share of the race
    for p in prior:
        race = session(p, "Race")
        if not race or not race["total_laps"]:
            continue
        fuel = FUEL_GAIN_OVER_RACE / race["total_laps"]
        for st in race["stints"]:
            comp = st["compound"]
            if comp not in DRY_COMPOUNDS:
                continue
            ages = [l[1] for l in st["laps"] if l[1] is not None]
            if ages:
                shares[comp].append((max(ages) + 1) / race["total_laps"])
            fit = stint_deg(st, True, fuel)
            if fit:
                team = p["drivers"].get(st["driver_number"], {}).get("team") or "Unknown"
                race_runs[comp].append((team, fit["deg"]))

    # This weekend: practice long runs, and the sprint if there was one.
    here_runs = defaultdict(list)      # compound -> [(deg, laps, session, driver)]
    fuel_here = FUEL_GAIN_OVER_RACE / race_laps
    for sess in raw["sessions"]:
        if sess["kind"] not in ("practice", "sprint"):
            continue
        for st in sess["stints"]:
            if st["compound"] not in DRY_COMPOUNDS:
                continue
            fit = stint_deg(st, sess["kind"] == "sprint", fuel_here)
            if fit:
                here_runs[st["compound"]].append(
                    (fit["deg"], fit["laps"], SESSION_LABEL[sess["session"]], st["driver_number"]))

    race_field = {c: median([r[1] for r in race_runs[c]]) for c in DRY_COMPOUNDS}
    n_race = sum(len(race_runs[c]) for c in DRY_COMPOUNDS)
    # Race stints do not separate the compounds cleanly (softs only get short,
    # late, low-fuel stints), so pool them into one wear rate for a medium and
    # spread it across compounds with COMPOUND_DEG_RATIO.
    pooled = median([r[1] / COMPOUND_DEG_RATIO[c] for c in DRY_COMPOUNDS for r in race_runs[c]])

    life_share = {}
    for c in DRY_COMPOUNDS:
        v = sorted(shares[c])
        life_share[c] = v[min(len(v) - 1, int(LIFE_PERCENTILE * len(v)))] if len(v) >= 10 else DEFAULT_LIFE_SHARE[c]

    # Team tyre-management index: team deg / field deg on the same compound, in races.
    ratios = defaultdict(list)
    for c in DRY_COMPOUNDS:
        if not race_field[c] or race_field[c] <= 0:
            continue
        for team, deg in race_runs[c]:
            ratios[team].append(deg / race_field[c])
    current_teams = {d.get("team") for d in drivers.values()}
    team_index = {
        team: {"index": round(clip(statistics.median(v), 0.6, 1.5), 3), "stints": len(v)}
        for team, v in ratios.items() if len(v) >= 3 and team in current_teams
    }

    compounds = {}
    for c in DRY_COMPOUNDS:
        runs = here_runs[c]
        if pooled is not None:
            prior_deg = pooled * COMPOUND_DEG_RATIO[c] * deg_scale
            prior_source = f"{n_race} race stints from earlier 2026 rounds"
            if deg_scale != 1.0:
                prior_source += f" scaled x{deg_scale} for this circuit"
        else:
            prior_deg = DEFAULT_POOLED_DEG * COMPOUND_DEG_RATIO[c] * deg_scale
            prior_source = "a default rate (no earlier race this season)"
        if len(runs) >= 3:
            here = statistics.median(clip(r[0], 0.0, WEEKEND_RUN_CAP) for r in runs)
            n, k = len(runs), WEEKEND_RUN_PRIOR_WEIGHT
            deg = (n * here + k * prior_deg) / (n + k)
            source = f"{n} long runs this weekend blended with {prior_source}"
            conf = "HIGH" if n >= 12 else "MEDIUM"
        else:
            deg, source, conf = prior_deg, prior_source[0].upper() + prior_source[1:], "LOW"
        deg = clip(deg, *DEG_RANGE)
        compounds[c] = {
            "deg_per_lap": round(deg, 4),
            "life_laps": int(clip(round(life_share[c] * race_laps), 8, race_laps)),
            "life_source": (f"{int(LIFE_PERCENTILE * 100)}th percentile of {len(shares[c])} race stints in 2026"
                            if len(shares[c]) >= 10 else "default share of race distance"),
            "source": source,
            "confidence": conf,
            "weekend_runs": len(runs),
            "race_deg_per_lap": r3(race_field[c]),
            "race_runs": len(race_runs[c]),
        }
    # Harder compounds should not wear faster or die sooner than softer ones;
    # enforce the order where a thin sample says otherwise.
    for softer, harder in (("SOFT", "MEDIUM"), ("MEDIUM", "HARD")):
        if compounds[harder]["deg_per_lap"] > compounds[softer]["deg_per_lap"]:
            compounds[harder]["deg_per_lap"] = compounds[softer]["deg_per_lap"]
            compounds[harder]["source"] += " (capped at softer compound)"
            compounds[harder]["confidence"] = "LOW"
        if compounds[harder]["life_laps"] < compounds[softer]["life_laps"]:
            compounds[harder]["life_laps"] = compounds[softer]["life_laps"]

    # Pace offset between compounds, from drivers who ran both in the same practice session.
    best = defaultdict(dict)  # (session, driver) -> {compound: best lap}
    for sess in raw["sessions"]:
        if sess["kind"] != "practice":
            continue
        for st in sess["stints"]:
            laps = [l[2] for l in st["laps"] if l[2]]
            if laps and st["compound"] in DRY_COMPOUNDS:
                key = (sess["session"], st["driver_number"])
                best[key][st["compound"]] = min(laps + [best[key].get(st["compound"], 999)])

    def pair_offset(slow, fast):
        diffs = [b[slow] - b[fast] for b in best.values() if slow in b and fast in b]
        diffs = [d for d in diffs if -0.5 < d < 2.5]
        return (statistics.median(diffs), len(diffs)) if len(diffs) >= 4 else (None, len(diffs))

    m_s, n_ms = pair_offset("MEDIUM", "SOFT")
    h_m, n_hm = pair_offset("HARD", "MEDIUM")
    one_lap_m = clip(m_s, 0.1, 1.2) if m_s is not None else DEFAULT_OFFSET["MEDIUM"]
    # hards mostly run early on a green track, so cap that gap
    one_lap_h = one_lap_m + (clip(h_m, 0.1, 0.6) if h_m is not None
                             else DEFAULT_OFFSET["HARD"] - DEFAULT_OFFSET["MEDIUM"])
    for c, one_lap in (("SOFT", 0.0), ("MEDIUM", one_lap_m), ("HARD", one_lap_h)):
        compounds[c]["one_lap_offset"] = round(one_lap, 3)
        compounds[c]["pace_offset"] = round(one_lap * RACE_OFFSET_FACTOR, 3)
    compounds["SOFT"]["offset_source"] = "reference"
    compounds["MEDIUM"]["offset_source"] = (f"{n_ms} drivers ran both in one practice session"
                                            if m_s is not None else "default")
    compounds["HARD"]["offset_source"] = (f"{n_hm} drivers ran both in one practice session"
                                          if h_m is not None else "default")

    long_runs = sorted(
        ({"driver": drivers.get(dn, {}).get("acronym") or str(dn), "compound": c,
          "session": sess, "laps": laps, "deg_per_lap": round(deg, 3)}
         for c, runs in here_runs.items() for deg, laps, sess, dn in runs),
        key=lambda r: (-r["laps"], r["deg_per_lap"]),
    )[:12]
    teams = sorted(({"team": t, **v} for t, v in team_index.items()), key=lambda x: x["index"])
    return {
        "compounds": compounds,
        "teams": teams,
        "long_runs": long_runs,
        "prior_races": [p["name"].replace(" Grand Prix", "") for p in prior if session(p, "Race")],
    }


# ---------------------------------------------------------------------------
# 3. Weather + strategy
# ---------------------------------------------------------------------------

def build_weather(raw):
    sessions = []
    for s in raw["sessions"]:
        if s["kind"] == "race" or not s["weather"] or not s["weather"]["track_temp"]:
            continue
        w = s["weather"]
        sessions.append({
            "session": SESSION_LABEL.get(s["session"], s["session"]),
            "track_temp": w["track_temp"],
            "air_temp": w["air_temp"],
            "humidity": w["humidity"]["mean"] if w["humidity"] else None,
            "wind_speed": w["wind_speed"]["mean"] if w["wind_speed"] else None,
            "rain_share": w["rain_share"],
        })
    # Qualifying usually runs nearest to race time of day, so it is the best
    # guide to race track temperature; fall back to the hottest session.
    ref = next((s for s in sessions if s["session"] == "Quali"), None)
    if ref is None and sessions:
        ref = max(sessions, key=lambda s: s["track_temp"]["mean"])
    risk = raw.get("rain_risk") or []
    return {
        "sessions": sessions,
        "expected_track_temp": ref["track_temp"]["mean"] if ref else None,
        "expected_from": ref["session"] if ref else None,
        "rain_seen": [s["session"] for s in sessions if s["rain_share"] > 0],
        "rain_risk_notice": risk[-1]["message"] if risk else None,
    }


def scenarios_for(weather, race_laps):
    t = weather["expected_track_temp"] or 35.0
    dry_lap = max(MIN_STINT_LAPS + 1, round(DAMP_DRY_SHARE * race_laps))
    return [
        {"id": "expected", "label": "Expected", "kind": "dry", "track_temp": round(t, 1),
         "note": f"Dry, track about {t:.0f}°C as in {weather['expected_from'] or 'a typical session'}."},
        {"id": "cool", "label": "Cool / overcast", "kind": "dry", "track_temp": round(t - 10, 1),
         "note": "Dry but 10°C cooler track: less wear, hard tyres slower to switch on."},
        {"id": "hot", "label": "Hot", "kind": "dry", "track_temp": round(t + 10, 1),
         "note": "Dry and 10°C hotter track: more thermal degradation."},
        {"id": "damp", "label": "Damp start", "kind": "damp", "track_temp": round(t - 12, 1), "dry_lap": dry_lap,
         "note": f"Wet at the start, dry line by about lap {dry_lap}. Two-compound rule does not apply."},
        {"id": "wet", "label": "Wet race", "kind": "wet", "track_temp": round(t - 15, 1),
         "note": "Rain throughout, intermediates all race. No mandatory stop."},
    ]


def lap_cost_table(compound, params, scenario, expected_temp, race_laps):
    """table[race_lap][tyre_age] = seconds over the base lap."""
    kind = scenario["kind"]
    temp_factor = 1 + DEG_TEMP_SENSITIVITY * (scenario["track_temp"] - expected_temp) if kind == "dry" else 1.0
    temp_factor = clip(temp_factor, 0.6, 1.5)
    dry_lap = scenario.get("dry_lap", 0)
    inter_life = INTER_WET_LIFE_SHARE * race_laps
    table = [[0.0] * (race_laps + 1) for _ in range(race_laps + 2)]
    for lap in range(1, race_laps + 1):
        wet_track = kind == "wet" or (kind == "damp" and lap < dry_lap)
        for age in range(race_laps + 1):
            if compound == "INTERMEDIATE":
                if wet_track:
                    c = INTER_WET_OFFSET + INTER_DEG_WET * age
                    over = age - inter_life
                    if over > 0:
                        c += CLIFF_PENALTY * over * over
                else:
                    dry_laps = lap - dry_lap + 1 if kind == "damp" else age + 1
                    c = INTER_DRY_BASE + INTER_DRY_OVERHEAT * dry_laps
            else:
                p = params[compound]
                c = p["offset"] + p["deg"] * temp_factor * age
                over = age - p["life"] / temp_factor
                if over > 0:
                    c += CLIFF_PENALTY * over * over
                if kind == "dry" and scenario["track_temp"] < expected_temp - 5 and compound == "HARD":
                    c += 0.15  # cold track: hard struggles for temperature
                if wet_track:
                    c += SLICK_ON_WET_PENALTY
            table[lap][age] = c
    return table


def best_plans(tables, sequences, pit_loss, stops_allowed, race_laps):
    """Brute-force pit laps for every compound sequence; return plans sorted by time."""
    # prefix[c][start][n] = cost of running n laps on a new set of c from race lap `start`
    prefix = {}
    for c, table in tables.items():
        per_start = [[0.0]]
        for start in range(1, race_laps + 2):
            acc, row = 0.0, [0.0]
            for n in range(1, race_laps - start + 2):
                acc += table[start + n - 1][n - 1]
                row.append(acc)
            per_start.append(row)
        prefix[c] = per_start

    plans = []
    for seq in sequences:
        stops = len(seq) - 1
        if stops not in stops_allowed:
            continue
        best = None
        if stops == 0:
            best = (prefix[seq[0]][1][race_laps], [])
        elif stops == 1:
            for p1 in range(MIN_STINT_LAPS, race_laps - MIN_STINT_LAPS + 1):
                t = prefix[seq[0]][1][p1] + prefix[seq[1]][p1 + 1][race_laps - p1] + WARMUP_PENALTY[seq[1]]
                if best is None or t < best[0]:
                    best = (t, [p1])
        else:
            for p1 in range(MIN_STINT_LAPS, race_laps - 2 * MIN_STINT_LAPS + 1):
                a = prefix[seq[0]][1][p1]
                for p2 in range(p1 + MIN_STINT_LAPS, race_laps - MIN_STINT_LAPS + 1):
                    t = (a + prefix[seq[1]][p1 + 1][p2 - p1] + prefix[seq[2]][p2 + 1][race_laps - p2]
                         + WARMUP_PENALTY[seq[1]] + WARMUP_PENALTY[seq[2]])
                    if best is None or t < best[0]:
                        best = (t, [p1, p2])
        if best is None:
            continue
        total, pits = best
        total += stops * pit_loss
        bounds = [0] + pits + [race_laps]
        plans.append({
            "stops": stops,
            "pit_laps": pits,
            "stints": [{"compound": c, "from": bounds[i] + 1, "to": bounds[i + 1],
                        "laps": bounds[i + 1] - bounds[i]} for i, c in enumerate(seq)],
            "code": "-".join(COMPOUND_LETTER[c] for c in seq),
            "_total": total,
        })
    plans.sort(key=lambda p: p["_total"])
    return plans


def sequences_for(kind):
    if kind == "dry":
        seqs = [s for n in (2, 3) for s in product(DRY_COMPOUNDS, repeat=n) if len(set(s)) >= 2]
        return seqs, {1, 2}
    if kind == "damp":
        seqs = [("INTERMEDIATE",) + s for n in (1, 2) for s in product(DRY_COMPOUNDS, repeat=n)]
        return seqs, {1, 2}
    return [("INTERMEDIATE",), ("INTERMEDIATE", "INTERMEDIATE")], {0, 1}


def build_strategy(raw, prior, tyres, weather, sectors, race_laps):
    circuit = CIRCUITS.get(raw.get("location"), {})
    scenarios = scenarios_for(weather, race_laps)
    expected_temp = scenarios[0]["track_temp"]

    # Pit-lane time per team from earlier races, relative to the field.
    lane = defaultdict(list)
    for p in prior:
        race = session(p, "Race")
        for dn, t in (race or {}).get("pit_lane") or []:
            if t and 15 <= t <= 35:
                lane[p["drivers"].get(dn, {}).get("team") or "Unknown"].append(t)
    team_lane = {t: statistics.median(v) for t, v in lane.items() if len(v) >= 3}
    field_lane = median(list(team_lane.values()))
    if circuit.get("pit_loss"):
        base_pit, pit_source = circuit["pit_loss"], "typical green-flag loss at this circuit"
    elif field_lane:
        base_pit, pit_source = field_lane, "median pit-lane time at earlier 2026 races"
    else:
        base_pit, pit_source = DEFAULT_PIT_LOSS, "default"

    team_idx = {t["team"]: t["index"] for t in tyres["teams"]}
    grid = {d["driver_number"]: d["position"] for d in sectors["drivers"] if d["position"]}
    by_team = defaultdict(list)
    for dn, info in raw["drivers"].items():
        if info.get("team"):
            by_team[info["team"]].append({"acronym": info.get("acronym") or str(dn), "grid": grid.get(dn)})
    colors = {info["team"]: info.get("team_color") for info in raw["drivers"].values() if info.get("team")}

    out_teams = []
    for team in sorted(by_team):
        idx = team_idx.get(team, 1.0)
        # shrink the tyre index halfway to neutral: it comes from other circuits
        idx_used = 1 + (idx - 1) * 0.5
        params = {c: {"deg": tyres["compounds"][c]["deg_per_lap"] * idx_used,
                      "life": tyres["compounds"][c]["life_laps"] / idx_used,
                      "offset": tyres["compounds"][c]["pace_offset"]} for c in DRY_COMPOUNDS}
        delta = team_lane[team] - field_lane if team in team_lane and field_lane else 0.0
        pit_loss = base_pit + clip(delta, -1.5, 1.5)

        per_scenario = {}
        for sc in scenarios:
            seqs, allowed = sequences_for(sc["kind"])
            needed = {c for s in seqs for c in s}
            tables = {c: lap_cost_table(c, params, sc, expected_temp, race_laps) for c in needed}
            plans = best_plans(tables, seqs, pit_loss, allowed, race_laps)
            best_total = plans[0]["_total"]
            top, seen_one, seen_two = [], False, False
            for p in plans:
                keep = len(top) < 4
                if p["stops"] == 1 and not seen_one:
                    keep, seen_one = True, True
                if p["stops"] == 2 and not seen_two:
                    keep, seen_two = True, True
                if keep:
                    p = dict(p)
                    p["delta"] = round(p.pop("_total") - best_total, 1)
                    top.append(p)
            top.sort(key=lambda p: p["delta"])
            entry = {"plans": top[:6]}

            # Undercut: time gained on the in/out lap pair by stopping one lap
            # before a rival on the same plan.
            lead = top[0]
            if lead["stops"] >= 1 and sc["kind"] == "dry":
                first, second = lead["stints"][0]["compound"], lead["stints"][1]["compound"]
                pit = lead["pit_laps"][0]

                def gain(lap, first=first, second=second, tables=tables):
                    return tables[first][lap][lap - 1] - (tables[second][lap][0] + WARMUP_PENALTY[second])

                entry["undercut"] = {
                    "at_pit_lap": round(gain(pit), 2),
                    "five_laps_early": round(gain(max(MIN_STINT_LAPS, pit - 5)), 2),
                    "from": first, "to": second,
                }
            per_scenario[sc["id"]] = entry

        out_teams.append({
            "team": team,
            "team_color": colors.get(team) or "#888888",
            "drivers": sorted(by_team[team], key=lambda d: (d["grid"] is None, d["grid"] or 0, d["acronym"])),
            "pit_loss": round(pit_loss, 1),
            "tyre_index": round(idx, 3),
            "scenarios": per_scenario,
        })

    hard_life = tyres["compounds"]["HARD"]["life_laps"]
    medium_life = tyres["compounds"]["MEDIUM"]["life_laps"]
    return {
        "race_laps": race_laps,
        "track_position": bool(circuit.get("track_position")),
        "pit_loss_source": pit_source,
        "scenarios": scenarios,
        "teams": out_teams,
        "safety_car": {
            "hard_to_flag_from_lap": max(1, race_laps - hard_life + 1),
            "medium_to_flag_from_lap": max(1, race_laps - medium_life + 1),
        },
    }


def assumptions(raw, sectors, tyres, strategy):
    m = sectors["method"]
    learned = ", ".join(m["learned_from"]) or "defaults (no comparable earlier weekend)"
    deg_scale = CIRCUITS.get(raw.get("location"), {}).get("deg_scale", 1.0)
    prior = ", ".join(tyres["prior_races"]) or "none, so defaults are used"
    out = [
        "This is a pre-race model: it uses this weekend's practice, qualifying and sprint sessions and the "
        "races of earlier rounds, never this round's Grand Prix.",
        f"Sector prediction: fastest sector of the last session before qualifying x{m['track_evolution']} track "
        f"evolution, plus each driver's gap in the lead-up sessions (recency {LEADUP_RECENCY}x per session) scaled "
        f"by {m['gap_shrink']}. Both factors measured on: {learned}.",
        f"Earlier races feeding the tyre model: {prior}.",
        f"Degradation is fuel-corrected assuming a car gains {FUEL_GAIN_OVER_RACE}s/lap from full to empty tanks.",
        "Only steady runs count: at least 6 practice or 8 race laps within about 3-4% of the stint median.",
        "Race stints are pooled into one wear rate and split across compounds at soft 1.5 : medium 1.0 : hard 0.7"
        + (f", then scaled by {deg_scale} for this circuit" if deg_scale != 1.0 else "")
        + f". Where a compound has three or more clean long runs this weekend, their median is blended in, "
        f"with the earlier-race rate counting as {WEEKEND_RUN_PRIOR_WEIGHT} extra runs.",
        f"Tyre life is the {int(LIFE_PERCENTILE * 100)}th-percentile stint length teams ran on each compound in "
        "earlier 2026 races, as a share of race distance; past it the tyre loses time quickly.",
        f"Compound pace gaps are measured on single practice laps and halved (x{RACE_OFFSET_FACTOR}) for race trim.",
        f"Pit-stop cost: {strategy['pit_loss_source']}, adjusted by up to 1.5s for each team's 2026 pit-lane times.",
        f"Race distance is taken as {strategy['race_laps']} laps.",
        f"Track temperature changes degradation by {DEG_TEMP_SENSITIVITY * 100:.0f}% per °C (assumed, not measured).",
        "Team tyre index is the team's race degradation relative to the field at earlier 2026 races, "
        "applied at half strength.",
        "Compound names are compared across circuits even though the underlying Pirelli compounds differ.",
        "Wet and damp scenarios use assumed intermediate pace rather than measured wet running.",
        "Strategies are ranked on total race time only. Track position, traffic and safety cars are not simulated, "
        "and one-stop and two-stop plans are both listed because the stop rules are not checked here.",
    ]
    return out


def build_round(rnd, raws):
    """Insights payload for one round, or None when the weekend has no usable running yet."""
    raw = raws[rnd]
    if not leadup_sessions(raw) and not session(raw, "Qualifying"):
        return None
    prior = [raws[r] for r in sorted(raws) if r < rnd][-PRIOR_RACES:]
    race_laps = race_laps_for(raw)

    sectors = build_sectors(raw, prior)
    if not sectors["drivers"]:
        return None
    tyres = build_tyres(raw, prior, race_laps)
    weather = build_weather(raw)
    strategy = build_strategy(raw, prior, tyres, weather, sectors, race_laps)
    return {
        "generated": datetime.now(timezone.utc).isoformat(),
        "round": rnd,
        "event": raw["name"],
        "location": raw.get("location"),
        "sectors": sectors,
        "tyres": tyres,
        "weather": weather,
        "strategy": strategy,
        "assumptions": assumptions(raw, sectors, tyres, strategy),
    }


def build_rounds(rounds=None, from_round=None, quiet=False):
    raws = load_raws()
    targets = sorted(raws)
    if rounds:
        targets = [r for r in targets if r in rounds]
    if from_round:
        targets = [r for r in targets if r >= from_round]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    built = []
    for rnd in targets:
        payload = build_round(rnd, raws)
        if payload is None:
            continue
        with open(out_path(rnd), "w") as f:
            json.dump(payload, f, separators=(",", ":"))
        built.append(rnd)
        if not quiet:
            err = payload["sectors"]["summary"].get("prediction_error")
            lead = payload["strategy"]["teams"][0]["scenarios"]["expected"]["plans"][0]
            print(f"  R{rnd:02d} {payload['event']:<28} "
                  f"sector MAE {str(err['sector_mae']) + 's' if err else 'n/a (wet or no qualifying)'}  "
                  f"expected: {lead['code']} pit {lead['pit_laps']}")
    return built


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--round", type=int, nargs="+", help="round numbers to build (default: all fetched)")
    args = parser.parse_args()
    if not any(RAW_DIR.glob("round_*.json")):
        raise SystemExit(f"No data in {RAW_DIR}. Run scripts/fetch_strategy.py first.")
    built = build_rounds(rounds=args.round)
    print(f"Wrote {len(built)} insights file(s) to {OUT_DIR}")


if __name__ == "__main__":
    main()
