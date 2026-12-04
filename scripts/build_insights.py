#!/usr/bin/env python3
"""Build the Strategy & Sectors insights for the Monaco dashboard.

Inputs  : data/monaco_strategy_raw.json  (scripts/fetch_monaco_strategy.py)
          data/analysis_raw.json         (scripts/fetch_and_analyze.py)
          data/monaco_predictions.json   (scripts/predict_monaco.py)
Output  : data/monaco_insights.json

Three models:
  1. Qualifying sectors - sector times predicted from practice, compared with
     what was actually set, plus each driver's ideal lap.
  2. Tyre degradation   - seconds lost per lap of tyre age, per compound.
  3. Race strategy      - best stint plans per team under five weather scenarios.

Everything that is assumed rather than measured is a named constant below and
is repeated in the output under "assumptions".
"""

import json
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from itertools import product
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW_PATH = ROOT / "data" / "monaco_strategy_raw.json"
ANALYSIS_PATH = ROOT / "data" / "analysis_raw.json"
PREDICTIONS_PATH = ROOT / "data" / "monaco_predictions.json"
OUT_PATH = ROOT / "data" / "monaco_insights.json"

RACE_LAPS = 78
SECTORS = ("s1", "s2", "s3")
PRACTICE_ORDER = ["Practice 1", "Practice 2", "Practice 3"]
SESSION_LABEL = {"Practice 1": "FP1", "Practice 2": "FP2", "Practice 3": "FP3", "Qualifying": "Quali"}

# ---- assumptions (not measured) -------------------------------------------
PRACTICE_RECENCY = 1.65          # same decay the race model uses; FP3 counts most
DEFAULT_TRACK_EVOLUTION = 0.985  # quali/FP3 fastest-time ratio if it can't be measured
DEFAULT_GAP_SHRINK = 0.7         # quali/FP3 field-spread ratio if it can't be measured
FUEL_GAIN_OVER_RACE = 2.7        # s/lap a car gains from full to empty tanks
MONACO_DEG_SCALE = 0.6           # Monaco tyre wear vs an average circuit (fallback only)
DEG_TEMP_SENSITIVITY = 0.02      # +2% degradation per degree C of track temperature
MONACO_PIT_LOSS = 20.0           # s lost by a green-flag stop at Monaco, field average
COMPOUND_DEG_RATIO = {"SOFT": 1.5, "MEDIUM": 1.0, "HARD": 0.7}  # wear rate vs the medium
LIFE_PERCENTILE = 0.9            # tyre life = this percentile of 2026 race stint lengths
DEFAULT_LIFE_SHARE = {"SOFT": 0.45, "MEDIUM": 0.6, "HARD": 0.8}  # share of race distance
CLIFF_PENALTY = 0.02             # s/lap^2 beyond the tyre's life
RACE_OFFSET_FACTOR = 0.5         # compound gaps in race trim vs single-lap practice gaps
INTER_WET_LIFE = 50              # laps an intermediate lasts on a wet track
MIN_STINT_LAPS = 6
WARMUP_PENALTY = {"SOFT": 0.3, "MEDIUM": 0.7, "HARD": 1.2, "INTERMEDIATE": 0.5}
DEFAULT_OFFSET = {"SOFT": 0.0, "MEDIUM": 0.55, "HARD": 1.0}    # single-lap pace vs a new soft
INTER_WET_OFFSET = 9.0           # inters on a wet track vs a new soft in the dry
INTER_DEG_WET = 0.02
INTER_DRY_OVERHEAT = 0.35        # s/lap^2-ish growth of an inter on a dry line
INTER_DRY_BASE = 3.0             # s/lap an inter gives away once the line is dry
SLICK_ON_WET_PENALTY = 12.0      # s/lap for a slick before the track is ready
DAMP_DRY_LAP = 18                # "damp start" scenario: slicks work from this lap
DRY_COMPOUNDS = ("SOFT", "MEDIUM", "HARD")
COMPOUND_LETTER = {"SOFT": "S", "MEDIUM": "M", "HARD": "H", "INTERMEDIATE": "I"}


def load(path):
    with open(path) as f:
        return json.load(f)


def median(values, default=None):
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else default


def r3(x):
    return None if x is None else round(x, 3)


def clip(x, lo, hi):
    return max(lo, min(hi, x))


# ---------------------------------------------------------------------------
# 1. Qualifying sectors
# ---------------------------------------------------------------------------

def session_bests(session):
    """Per driver: best lap and best s1/s2/s3 in one session."""
    out = defaultdict(lambda: {"lap": None, "s1": None, "s2": None, "s3": None})
    for st in session["stints"]:
        d = out[st["driver_number"]]
        for _n, _age, lap, s1, s2, s3 in st["laps"]:
            for key, val in (("lap", lap), ("s1", s1), ("s2", s2), ("s3", s3)):
                if val and (d[key] is None or val < d[key]):
                    d[key] = val
    return dict(out)


def learn_fp3_to_quali(analysis):
    """Measure, on earlier 2026 weekends that had both FP3 and qualifying,
    how much the fastest time drops and how much the field spread closes up."""
    best = defaultdict(dict)  # (meeting, session) -> {driver: best lap}
    for dn, info in analysis["driver"].items():
        for lap in info["laps"]:
            if lap["meeting"] != "Monaco GP":
                best[(lap["meeting"], lap["session"])][dn] = lap["best"]
    evo, shrink, used = [], [], []
    for (meeting, sess), fp3 in best.items():
        if sess != "Practice Practice 3":
            continue
        quali = best.get((meeting, "Qualifying Qualifying"))
        if not quali:
            continue
        common = [d for d in fp3 if d in quali]
        if len(common) < 10:
            continue
        fp3_min, q_min = min(fp3[d] for d in common), min(quali[d] for d in common)
        fp3_spread = statistics.median(fp3[d] - fp3_min for d in common)
        q_spread = statistics.median(quali[d] - q_min for d in common)
        if fp3_spread > 0:
            evo.append(q_min / fp3_min)
            shrink.append(q_spread / fp3_spread)
            used.append(meeting)
    return {
        "evolution": median(evo, DEFAULT_TRACK_EVOLUTION),
        "shrink": clip(median(shrink, DEFAULT_GAP_SHRINK), 0.3, 1.2),
        "meetings": used,
    }


def build_sectors(raw, analysis, predictions, drivers):
    monaco = {s["session"]: s for s in raw["sessions"] if s["meeting"] == "Monaco GP"}
    bests = {name: session_bests(s) for name, s in monaco.items()}
    practice = [p for p in PRACTICE_ORDER if p in bests]
    quali = bests.get("Qualifying")
    learned = learn_fp3_to_quali(analysis)

    # --- prediction from practice only ---
    pred = {}
    if practice:
        fastest = {p: {k: min((b[k] for b in bests[p].values() if b[k]), default=None) for k in SECTORS}
                   for p in practice}
        last = practice[-1]
        base = {k: fastest[last][k] * learned["evolution"] for k in SECTORS}
        all_drivers = {dn for p in practice for dn in bests[p]}
        for dn in all_drivers:
            row = {}
            for k in SECTORS:
                num = den = 0.0
                for p in practice:
                    val = bests[p].get(dn, {}).get(k)
                    if val and fastest[p][k]:
                        w = PRACTICE_RECENCY ** PRACTICE_ORDER.index(p)
                        num += w * (val - fastest[p][k])
                        den += w
                row[k] = base[k] + learned["shrink"] * num / den if den else None
            if all(row[k] for k in SECTORS):
                row["lap"] = sum(row[k] for k in SECTORS)
                pred[dn] = row

    order = [q["driver_number"] for q in predictions["qualifying"]]
    grid = {q["driver_number"]: q for q in predictions["qualifying"]}
    for dn in sorted(set(pred) | set(quali or {})):
        if dn not in order:
            order.append(dn)

    actual_fast = {}
    if quali:
        actual_fast = {k: min((b[k] for b in quali.values() if b[k]), default=None) for k in SECTORS}
    pred_fast = {k: min((p[k] for p in pred.values()), default=None) for k in SECTORS}

    rows, lap_err, sector_err = [], [], []
    for dn in order:
        info = drivers.get(dn, {})
        g = grid.get(dn, {})
        row = {
            "driver_number": dn,
            "acronym": info.get("acronym", str(dn)),
            "full_name": info.get("full_name", ""),
            "team": info.get("team", ""),
            "team_color": g.get("team_color", "#888888"),
            "position": g.get("position"),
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
        if a and all(a[k] for k in SECTORS):
            ideal = sum(a[k] for k in SECTORS)
            lap = a["lap"]
            row["actual"] = {
                **{k: r3(a[k]) for k in SECTORS},
                "lap": r3(lap),
                "ideal": r3(ideal),
                "left": r3(max(0.0, lap - ideal)) if lap else None,
                "gaps": {k: r3(a[k] - actual_fast[k]) for k in SECTORS},
            }
            if p:
                row["error"] = {k: r3(p[k] - a[k]) for k in SECTORS}
                row["error"]["lap"] = r3(p["lap"] - lap) if lap else None
                sector_err += [abs(p[k] - a[k]) for k in SECTORS]
                if lap:
                    lap_err.append(abs(p["lap"] - lap))
        for name in practice + (["Qualifying"] if quali else []):
            b = bests[name].get(dn)
            if b and all(b[k] for k in SECTORS):
                row["trend"][SESSION_LABEL[name]] = [r3(b[k]) for k in SECTORS]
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
        pole = min((r for r in with_actual if r["actual"]["lap"]), key=lambda r: r["actual"]["lap"])
        summary["pole"] = {"acronym": pole["acronym"], "lap": pole["actual"]["lap"]}
        most = max((r for r in with_actual if r["actual"]["left"] is not None),
                   key=lambda r: r["actual"]["left"])
        summary["most_left"] = {"acronym": most["acronym"], "left": most["actual"]["left"]}
        best_ideal = min(with_actual, key=lambda r: r["actual"]["ideal"])
        summary["best_ideal"] = {"acronym": best_ideal["acronym"], "lap": best_ideal["actual"]["ideal"]}
    if lap_err:
        summary["prediction_error"] = {
            "lap_mae": r3(statistics.mean(lap_err)),
            "sector_mae": r3(statistics.mean(sector_err)),
            "drivers": len(lap_err),
        }

    return {
        "has_qualifying": bool(quali),
        "practice_sessions": [SESSION_LABEL[p] for p in practice],
        "method": {
            "track_evolution": round(learned["evolution"], 4),
            "gap_shrink": round(learned["shrink"], 3),
            "learned_from": learned["meetings"],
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


def stint_deg(stint, session):
    """Fuel-corrected degradation (s per lap of tyre age) for one stint, or None."""
    pts = [(age, lap, n) for n, age, lap, *_ in stint["laps"] if lap and age is not None]
    if session["kind"] == "race":
        pts = [p for p in pts if p[2] > 2]           # drop the start
        min_laps, band = 8, 1.04
    else:
        min_laps, band = 6, 1.03
    if len(pts) < min_laps:
        return None
    med = statistics.median(p[1] for p in pts)
    clean = [p for p in pts if p[1] <= med * band and p[1] >= med * 0.97]
    if len(clean) < min_laps or len(clean) < 0.6 * len(pts):
        return None  # not a steady run (push / cool-down laps, or neutralised)
    if max(p[0] for p in clean) - min(p[0] for p in clean) < min_laps - 1:
        return None
    slope = fit_slope([(p[0], p[1]) for p in clean])
    if slope is None:
        return None
    total = session["total_laps"] if session["kind"] == "race" else RACE_LAPS
    deg = slope + FUEL_GAIN_OVER_RACE / max(total, 1)
    if not -0.05 <= deg <= 0.5:
        return None
    return {"deg": deg, "laps": len(clean)}


def build_tyres(raw, drivers):
    race_runs = defaultdict(list)          # compound -> [(team, deg, laps)]
    monaco_runs = defaultdict(list)        # compound -> [(team, deg, laps, session, driver)]
    for session in raw["sessions"]:
        for st in session["stints"]:
            comp = st["compound"]
            if comp not in DRY_COMPOUNDS:
                continue
            fit = stint_deg(st, session)
            if not fit:
                continue
            team = drivers.get(st["driver_number"], {}).get("team", "Unknown")
            if session["meeting"] == "Monaco GP":
                monaco_runs[comp].append((team, fit["deg"], fit["laps"],
                                          SESSION_LABEL[session["session"]], st["driver_number"]))
            elif session["kind"] == "race":
                race_runs[comp].append((team, fit["deg"], fit["laps"]))

    race_field = {c: median([r[1] for r in race_runs[c]]) for c in DRY_COMPOUNDS}
    # Race stints do not separate the compounds cleanly (softs only get short,
    # late, low-fuel stints), so pool them into one wear rate for a medium and
    # spread it across compounds with COMPOUND_DEG_RATIO.
    pooled = median([r[1] / COMPOUND_DEG_RATIO[c] for c in DRY_COMPOUNDS for r in race_runs[c]])

    # Tyre life: how far teams were willing to push each compound in 2026 races,
    # as a share of race distance.
    shares = defaultdict(list)
    for session in raw["sessions"]:
        if session["kind"] != "race" or not session["total_laps"]:
            continue
        for st in session["stints"]:
            ages = [l[1] for l in st["laps"] if l[1] is not None]
            if ages and st["compound"] in DRY_COMPOUNDS:
                shares[st["compound"]].append((max(ages) + 1) / session["total_laps"])
    life_share = {}
    for c in DRY_COMPOUNDS:
        v = sorted(shares[c])
        life_share[c] = v[min(len(v) - 1, int(LIFE_PERCENTILE * len(v)))] if len(v) >= 10 else DEFAULT_LIFE_SHARE[c]

    # Team tyre-management index: team deg / field deg on the same compound, in races.
    ratios = defaultdict(list)
    for c in DRY_COMPOUNDS:
        if not race_field[c] or race_field[c] <= 0:
            continue
        for team, deg, _laps in race_runs[c]:
            ratios[team].append(deg / race_field[c])
    team_index = {
        team: {"index": round(clip(statistics.median(v), 0.6, 1.5), 3), "stints": len(v)}
        for team, v in ratios.items() if len(v) >= 3
    }

    # Monaco estimate per compound.
    compounds = {}
    for c in DRY_COMPOUNDS:
        runs = monaco_runs[c]
        if len(runs) >= 3:
            deg = max(0.005, statistics.median(r[1] for r in runs))
            source, conf = f"{len(runs)} Monaco practice long runs", "HIGH" if len(runs) >= 8 else "MEDIUM"
        elif pooled is not None:
            deg = max(0.005, pooled * COMPOUND_DEG_RATIO[c] * MONACO_DEG_SCALE)
            n_race = sum(len(race_runs[x]) for x in DRY_COMPOUNDS)
            source, conf = f"{n_race} race stints from 2026, scaled to Monaco", "LOW"
        else:
            deg, source, conf = 0.03 * COMPOUND_DEG_RATIO[c], "default", "LOW"
        compounds[c] = {
            "deg_per_lap": round(deg, 4),
            "life_laps": int(clip(round(life_share[c] * RACE_LAPS), 10, RACE_LAPS)),
            "life_source": f"{int(LIFE_PERCENTILE * 100)}th percentile of {len(shares[c])} race stints in 2026",
            "source": source,
            "confidence": conf,
            "monaco_runs": len(runs),
            "race_deg_per_lap": r3(race_field[c]),
            "race_runs": len(race_runs[c]),
        }
    # Harder compounds should not wear faster than softer ones; enforce the order
    # where a thin sample says otherwise.
    for softer, harder in (("SOFT", "MEDIUM"), ("MEDIUM", "HARD")):
        if compounds[harder]["deg_per_lap"] > compounds[softer]["deg_per_lap"]:
            compounds[harder]["deg_per_lap"] = compounds[softer]["deg_per_lap"]
            compounds[harder]["source"] += " (capped at softer compound)"
            compounds[harder]["confidence"] = "LOW"

    # Pace offset between compounds, from drivers who ran both in the same Monaco session.
    best = defaultdict(dict)  # (session, driver) -> {compound: best lap}
    for session in raw["sessions"]:
        if session["meeting"] != "Monaco GP" or session["kind"] != "practice":
            continue
        for st in session["stints"]:
            laps = [l[2] for l in st["laps"] if l[2]]
            if laps and st["compound"] in DRY_COMPOUNDS:
                key = (session["session"], st["driver_number"])
                best[key][st["compound"]] = min(laps + [best[key].get(st["compound"], 999)])
    def pair_offset(slow, fast):
        diffs = [b[slow] - b[fast] for b in best.values() if slow in b and fast in b]
        diffs = [d for d in diffs if -0.5 < d < 2.5]
        return (statistics.median(diffs), len(diffs)) if len(diffs) >= 4 else (None, len(diffs))
    m_s, n_ms = pair_offset("MEDIUM", "SOFT")
    h_m, n_hm = pair_offset("HARD", "MEDIUM")
    one_lap_m = clip(m_s, 0.1, 1.2) if m_s is not None else DEFAULT_OFFSET["MEDIUM"]
    # hards mostly ran early in FP1 on a green track, so cap that gap
    one_lap_h = one_lap_m + (clip(h_m, 0.1, 0.6) if h_m is not None
                             else DEFAULT_OFFSET["HARD"] - DEFAULT_OFFSET["MEDIUM"])
    off_m, off_h = one_lap_m * RACE_OFFSET_FACTOR, one_lap_h * RACE_OFFSET_FACTOR
    compounds["SOFT"]["one_lap_offset"] = 0.0
    compounds["MEDIUM"]["one_lap_offset"] = round(one_lap_m, 3)
    compounds["HARD"]["one_lap_offset"] = round(one_lap_h, 3)
    compounds["SOFT"]["pace_offset"] = 0.0
    compounds["MEDIUM"]["pace_offset"] = round(off_m, 3)
    compounds["HARD"]["pace_offset"] = round(off_h, 3)
    compounds["SOFT"]["offset_source"] = "reference"
    compounds["MEDIUM"]["offset_source"] = (f"{n_ms} drivers ran both in one practice session"
                                            if m_s is not None else "default")
    compounds["HARD"]["offset_source"] = (f"{n_hm} drivers ran both in one practice session"
                                          if h_m is not None else "default")

    long_runs = sorted(
        ({"driver": drivers.get(dn, {}).get("acronym", str(dn)), "team": team, "compound": c,
          "session": sess, "laps": laps, "deg_per_lap": round(deg, 3)}
         for c, runs in monaco_runs.items() for team, deg, laps, sess, dn in runs),
        key=lambda r: (-r["laps"], r["deg_per_lap"]),
    )[:12]

    teams = sorted(
        ({"team": t, **v} for t, v in team_index.items()), key=lambda x: x["index"]
    )
    return {"compounds": compounds, "teams": teams, "monaco_long_runs": long_runs}


# ---------------------------------------------------------------------------
# 3. Weather + strategy
# ---------------------------------------------------------------------------

def build_weather(raw):
    sessions = []
    for s in raw["sessions"]:
        if s["meeting"] != "Monaco GP" or not s["weather"]:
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
    # Qualifying runs at the same time of day as the race, so it is the best
    # guide to race track temperature; fall back to the hottest practice.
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


def scenarios_for(weather):
    t = weather["expected_track_temp"] or 38.0
    return [
        {"id": "expected", "label": "Expected", "kind": "dry", "track_temp": round(t, 1),
         "note": f"Dry, track about {t:.0f}°C as in {weather['expected_from'] or 'practice'}."},
        {"id": "cool", "label": "Cool / overcast", "kind": "dry", "track_temp": round(t - 10, 1),
         "note": "Dry but 10°C cooler track: less wear, hard tyres slower to switch on."},
        {"id": "hot", "label": "Hot", "kind": "dry", "track_temp": round(t + 10, 1),
         "note": "Dry and 10°C hotter track: more thermal degradation."},
        {"id": "damp", "label": "Damp start", "kind": "damp", "track_temp": round(t - 12, 1),
         "note": f"Wet at the start, dry line by about lap {DAMP_DRY_LAP}. Two-compound rule does not apply."},
        {"id": "wet", "label": "Wet race", "kind": "wet", "track_temp": round(t - 15, 1),
         "note": "Rain throughout, intermediates all race. No mandatory stop."},
    ]


def lap_cost_table(compound, params, scenario, expected_temp):
    """cost[start_lap][n] is awkward for wet/dry transitions, so return a
    function-free table: per (race_lap, tyre_age) seconds over the base lap."""
    kind = scenario["kind"]
    temp_factor = 1 + DEG_TEMP_SENSITIVITY * (scenario["track_temp"] - expected_temp) if kind == "dry" else 1.0
    temp_factor = clip(temp_factor, 0.6, 1.5)
    table = [[0.0] * (RACE_LAPS + 1) for _ in range(RACE_LAPS + 2)]
    for lap in range(1, RACE_LAPS + 1):
        wet_track = kind == "wet" or (kind == "damp" and lap < DAMP_DRY_LAP)
        for age in range(RACE_LAPS + 1):
            if compound == "INTERMEDIATE":
                if wet_track:
                    c = INTER_WET_OFFSET + INTER_DEG_WET * age
                    over = age - INTER_WET_LIFE
                    if over > 0:
                        c += CLIFF_PENALTY * over * over
                else:
                    dry_laps = lap - DAMP_DRY_LAP + 1 if kind == "damp" else age + 1
                    c = INTER_DRY_BASE + INTER_DRY_OVERHEAT * dry_laps
            else:
                p = params[compound]
                deg = p["deg"] * temp_factor
                c = p["offset"] + deg * age
                over = age - p["life"] / temp_factor
                if over > 0:
                    c += CLIFF_PENALTY * over * over
                if kind == "dry" and scenario["track_temp"] < expected_temp - 5 and compound == "HARD":
                    c += 0.15  # cold track: hard struggles for temperature
                if wet_track:
                    c += SLICK_ON_WET_PENALTY
            table[lap][age] = c
    return table


def best_plans(tables, sequences, pit_loss, stops_allowed):
    """Brute-force pit laps for every compound sequence; return plans sorted by time."""
    # prefix[c][start][n] = cost of running n laps on a new set of c from race lap `start`
    prefix = {}
    for c, table in tables.items():
        per_start = []
        for start in range(RACE_LAPS + 2):
            acc, row = 0.0, [0.0]
            for n in range(1, RACE_LAPS - start + 2):
                acc += table[start + n - 1][n - 1] if start >= 1 else 0.0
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
            best = (prefix[seq[0]][1][RACE_LAPS], [])
        elif stops == 1:
            for p1 in range(MIN_STINT_LAPS, RACE_LAPS - MIN_STINT_LAPS + 1):
                t = prefix[seq[0]][1][p1] + prefix[seq[1]][p1 + 1][RACE_LAPS - p1] + WARMUP_PENALTY[seq[1]]
                if best is None or t < best[0]:
                    best = (t, [p1])
        else:
            for p1 in range(MIN_STINT_LAPS, RACE_LAPS - 2 * MIN_STINT_LAPS + 1):
                a = prefix[seq[0]][1][p1]
                for p2 in range(p1 + MIN_STINT_LAPS, RACE_LAPS - MIN_STINT_LAPS + 1):
                    t = (a + prefix[seq[1]][p1 + 1][p2 - p1] + prefix[seq[2]][p2 + 1][RACE_LAPS - p2]
                         + WARMUP_PENALTY[seq[1]] + WARMUP_PENALTY[seq[2]])
                    if best is None or t < best[0]:
                        best = (t, [p1, p2])
        total, pits = best
        total += stops * pit_loss
        bounds = [0] + pits + [RACE_LAPS]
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


def build_strategy(tyres, weather, analysis, predictions):
    scenarios = scenarios_for(weather)
    expected_temp = scenarios[0]["track_temp"]

    def stop_times(times):
        return [t for t in times if t and 15 <= t <= 35]
    team_stop = {t: median(stop_times(v)) for t, v in analysis.get("pit_times", {}).items()}
    field_stop = median(list(team_stop.values()), 22.0)
    team_idx = {t["team"]: t["index"] for t in tyres["teams"]}

    teams = sorted({q["team"] for q in predictions["race"]})
    colors = {q["team"]: q["team_color"] for q in predictions["race"]}
    grid = defaultdict(list)
    for q in predictions["race"]:
        grid[q["team"]].append({"acronym": q["acronym"], "grid": q["grid_position"]})

    out_teams = []
    for team in teams:
        idx = team_idx.get(team, 1.0)
        # shrink the tyre index halfway to neutral: it comes from other circuits
        idx_used = 1 + (idx - 1) * 0.5
        params = {c: {"deg": tyres["compounds"][c]["deg_per_lap"] * idx_used,
                      "life": tyres["compounds"][c]["life_laps"] / idx_used,
                      "offset": tyres["compounds"][c]["pace_offset"]} for c in DRY_COMPOUNDS}
        stop = team_stop.get(team)
        pit_loss = MONACO_PIT_LOSS + (clip(stop - field_stop, -1.5, 1.5) if stop else 0.0)

        per_scenario = {}
        for sc in scenarios:
            seqs, allowed = sequences_for(sc["kind"])
            needed = {c for s in seqs for c in s}
            tables = {c: lap_cost_table(c, params, sc, expected_temp) for c in needed}
            plans = best_plans(tables, seqs, pit_loss, allowed)
            best_total = plans[0]["_total"]
            top = []
            seen_one = seen_two = False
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
                def gain(lap):
                    old = tables[first][lap][lap - 1]
                    new = tables[second][lap][0] + WARMUP_PENALTY[second]
                    return old - new
                opens = next((l for l in range(MIN_STINT_LAPS, RACE_LAPS - MIN_STINT_LAPS) if gain(l) > 0), None)
                entry["undercut"] = {
                    "at_pit_lap": round(gain(pit), 2),
                    "five_laps_early": round(gain(max(MIN_STINT_LAPS, pit - 5)), 2),
                    "positive_from_lap": opens,
                    "from": first, "to": second,
                }
            per_scenario[sc["id"]] = entry

        out_teams.append({
            "team": team,
            "team_color": colors.get(team, "#888888"),
            "drivers": sorted(grid[team], key=lambda d: d["grid"]),
            "pit_loss": round(pit_loss, 1),
            "tyre_index": round(idx, 3),
            "scenarios": per_scenario,
        })

    # Safety-car window: from this lap a hard set fitted under caution reaches the flag.
    hard_life = tyres["compounds"]["HARD"]["life_laps"]
    medium_life = tyres["compounds"]["MEDIUM"]["life_laps"]
    return {
        "race_laps": RACE_LAPS,
        "scenarios": scenarios,
        "teams": out_teams,
        "safety_car": {
            "hard_to_flag_from_lap": max(1, RACE_LAPS - hard_life + 1),
            "medium_to_flag_from_lap": max(1, RACE_LAPS - medium_life + 1),
        },
    }


def assumptions(sectors):
    m = sectors["method"]
    learned = ", ".join(m["learned_from"]) or "defaults (no earlier weekend had FP3 and qualifying)"
    return [
        f"Sector prediction: FP3 fastest sector x{m['track_evolution']} track evolution, plus each driver's "
        f"practice gap (recency {PRACTICE_RECENCY}x per session) scaled by {m['gap_shrink']}. "
        f"Both factors measured on: {learned}.",
        f"Degradation is fuel-corrected assuming a car gains {FUEL_GAIN_OVER_RACE}s/lap from full to empty tanks.",
        "Only steady runs count: at least 6 practice or 8 race laps within about 3-4% of the stint median.",
        "Race stints are pooled into one wear rate and split across compounds at soft 1.5 : medium 1.0 : hard 0.7, "
        f"then scaled by {MONACO_DEG_SCALE} for Monaco, unless three or more clean Monaco long runs exist for a compound.",
        f"Tyre life is the {int(LIFE_PERCENTILE * 100)}th-percentile stint length teams ran on each compound in 2026 races, "
        "as a share of race distance; past it the tyre loses time quickly.",
        f"Compound pace gaps are measured on single practice laps and halved (x{RACE_OFFSET_FACTOR}) for race trim.",
        f"A green-flag stop costs {MONACO_PIT_LOSS}s at Monaco, adjusted by up to 1.5s for each team's 2026 pit times.",
        f"Track temperature changes degradation by {DEG_TEMP_SENSITIVITY * 100:.0f}% per °C (assumed, not measured).",
        "Team tyre index is the team's race degradation relative to the field at the five earlier 2026 races, "
        "applied at half strength.",
        "Compound names are compared across circuits even though the underlying Pirelli compounds differ.",
        "Wet and damp scenarios use assumed intermediate pace; no 2026 Monaco wet running exists to measure it.",
        "Strategies are ranked on total race time only. Track position, traffic and safety cars are not simulated, "
        "and one-stop and two-stop plans are both listed because the stop rules are not checked here.",
    ]


def main():
    for path in (RAW_PATH, ANALYSIS_PATH, PREDICTIONS_PATH):
        if not path.exists():
            raise SystemExit(f"Missing {path}. Run the fetch scripts and predict_monaco.py first.")
    raw, data, predictions = load(RAW_PATH), load(ANALYSIS_PATH), load(PREDICTIONS_PATH)
    drivers = {int(k): v for k, v in data["drivers"].items()}

    sectors = build_sectors(raw, data["analysis"], predictions, drivers)
    tyres = build_tyres(raw, drivers)
    weather = build_weather(raw)
    strategy = build_strategy(tyres, weather, data["analysis"], predictions)

    payload = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "event": predictions.get("event", "Monaco Grand Prix 2026"),
        "sectors": sectors,
        "tyres": tyres,
        "weather": weather,
        "strategy": strategy,
        "assumptions": assumptions(sectors),
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_PATH, "w") as f:
        json.dump(payload, f, separators=(",", ":"))
    print(f"Wrote {OUT_PATH} ({OUT_PATH.stat().st_size / 1024:.0f} KB)")
    s = sectors["summary"]
    if "prediction_error" in s:
        print(f"  Sector model error: lap MAE {s['prediction_error']['lap_mae']}s, "
              f"sector MAE {s['prediction_error']['sector_mae']}s")
    for c, v in tyres["compounds"].items():
        print(f"  {c:<7} deg {v['deg_per_lap']:.3f}s/lap  life {v['life_laps']}  "
              f"offset +{v['pace_offset']:.2f}s  [{v['source']}]")
    lead = strategy["teams"][0]
    print(f"  {lead['team']} expected: " + ", ".join(
        f"{p['code']} @{p['pit_laps']} +{p['delta']}" for p in lead["scenarios"]["expected"]["plans"][:3]))


if __name__ == "__main__":
    main()
