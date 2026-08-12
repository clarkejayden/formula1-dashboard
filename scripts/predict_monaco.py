#!/usr/bin/env python3
"""Predict Monaco qualifying and race positions/lap times from intelligence data."""

import json
import statistics
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "analysis_raw.json"
HISTORY_PATH = ROOT / "data" / "monaco_history.json"
OUT_PATH = ROOT / "data" / "monaco_predictions.json"

MONACO_RACE_PACE_BASE = 76.40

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
}

# Higher index = more recent. Exponential weighting favours latest sessions.
RECENCY_INDEX = {
    ("Australian GP", None): 0,
    ("Chinese GP", None): 1,
    ("Japanese GP", None): 2,
    ("Miami GP", None): 3,
    ("Canadian GP", None): 4,
    ("Monaco GP", "Practice Practice 1"): 5,
    ("Monaco GP", "Practice Practice 2"): 6,
    ("Monaco GP", "Practice Practice 3"): 7,
    ("Monaco GP", "Qualifying Qualifying"): 8,
}

RECENCY_DECAY = 1.65  # steeper curve — recent 2026 sessions dominate

# Only meetings at or above this index count as "recent season form"
RECENT_FORM_MIN_INDEX = 2  # Japan GP onward (excludes Australia, China)

# Historical Monaco GP year weights — capped well below 2026 Monaco sessions
MONACO_HIST_YEAR_WEIGHT = {2023: 0.6, 2024: 0.9, 2025: 1.2}

# Neutral baseline for drivers with no prior Monaco starts
HIST_QUALI_DEFAULT = 1.2
HIST_RACE_DEFAULT = 12.0


def load_data():
    with open(DATA_PATH) as f:
        return json.load(f)


def load_history():
    if not HISTORY_PATH.exists():
        return {}
    with open(HISTORY_PATH) as f:
        return json.load(f).get("drivers", {})


def hist_quali_score(acronym, history):
    """Weighted avg quali gap to pole at prior Monaco GPs. Lower = better."""
    entries = history.get(acronym, {}).get("quali", [])
    if not entries:
        return HIST_QUALI_DEFAULT
    pairs = [(e["gap_to_pole"], MONACO_HIST_YEAR_WEIGHT.get(e["year"], 1.0)) for e in entries]
    return weighted_avg(pairs)


def hist_race_score(acronym, history):
    """Weighted avg race finish at prior Monaco GPs. Lower = better."""
    entries = history.get(acronym, {}).get("race", [])
    if not entries:
        return HIST_RACE_DEFAULT
    pairs = []
    for e in entries:
        pos = 18 if e.get("dnf") else e["position"]
        pairs.append((pos, MONACO_HIST_YEAR_WEIGHT.get(e["year"], 1.0)))
    return weighted_avg(pairs)


def hist_monaco_bonus(acronym, history, scale=1.0):
    """Bonus for Monaco wins/podiums — subtracted from sort key (lower = better)."""
    bonus = 0.0
    for e in history.get(acronym, {}).get("race", []):
        w = MONACO_HIST_YEAR_WEIGHT.get(e["year"], 1.0)
        if e.get("won"):
            bonus += 0.20 * w
        elif e.get("podium"):
            bonus += 0.08 * w
    for e in history.get(acronym, {}).get("quali", []):
        w = MONACO_HIST_YEAR_WEIGHT.get(e["year"], 1.0)
        if e["position"] == 1:
            bonus += 0.10 * w
    return bonus * scale


def hist_summary(acronym, history):
    """Human-readable Monaco history snippet for GUI."""
    h = history.get(acronym, {})
    if not h:
        return None
    wins = [e["year"] for e in h.get("race", []) if e.get("won")]
    poles = [e["year"] for e in h.get("quali", []) if e["position"] == 1]
    parts = []
    if wins:
        parts.append(f"won {', '.join(map(str, wins))}")
    if poles:
        parts.append(f"pole {', '.join(map(str, poles))}")
    avg_finish = hist_race_score(acronym, history)
    if h.get("race"):
        parts.append(f"avg finish P{avg_finish:.1f}")
    return "; ".join(parts) if parts else None


def recency_weight(meeting, session=None):
    key = (meeting, session)
    if key not in RECENCY_INDEX:
        key = (meeting, None)
    return RECENCY_DECAY ** RECENCY_INDEX.get(key, 0)


def meeting_recency_index(meeting, session=None):
    key = (meeting, session)
    if key not in RECENCY_INDEX:
        key = (meeting, None)
    return RECENCY_INDEX.get(key, 0)


def hist_influence_scale(has_quali, has_fp):
    """Prior-year Monaco history matters less when 2026 weekend data exists."""
    if has_quali:
        return 0.12
    if has_fp:
        return 0.30
    return 1.0


def weighted_avg(pairs):
    if not pairs:
        return None
    total_w = sum(w for _, w in pairs)
    if total_w == 0:
        return None
    return sum(v * w for v, w in pairs) / total_w


def best_quali_time(result):
    dur = result.get("duration")
    if dur is None:
        return None
    if isinstance(dur, list):
        valid = [x for x in dur if x is not None]
        return min(valid) if valid else None
    return float(dur)


def quali_gaps_to_pole(meetings, street_only=False):
    gaps = defaultdict(list)
    for m in meetings:
        if m["type"] == "monaco":
            continue
        if street_only and m["type"] != "street":
            continue
        w = recency_weight(m["name"])
        for s in m["sessions"]:
            if "Qualifying" not in s["type"]:
                continue
            rows = []
            for r in s["results"]:
                t = best_quali_time(r)
                if t:
                    rows.append((str(r["driver_number"]), t))
            if not rows:
                continue
            pole = min(t for _, t in rows)
            for dn, t in rows:
                gaps[dn].append((t - pole, w))
    return gaps


def _fp_bests(analysis):
    """FP1/FP2/FP3 best laps and gaps to each session best."""
    bests = {1: {}, 2: {}, 3: {}}
    labels = {1: "Practice 1", 2: "Practice 2", 3: "Practice 3"}
    for dn, info in analysis["driver"].items():
        for lap in info["laps"]:
            if lap["meeting"] != "Monaco GP":
                continue
            for n, label in labels.items():
                if label in lap["session"]:
                    bests[n][dn] = min(bests[n].get(dn, 999), lap["best"])

    gaps = {}
    session_poles = {}
    for n, b in bests.items():
        if b:
            pole = min(b.values())
            session_poles[n] = pole
            gaps[n] = {dn: t - pole for dn, t in b.items()}
        else:
            gaps[n] = {}
    return bests, gaps, session_poles


def monaco_quali_data(meetings):
    """Actual Monaco 2026 qualifying times and positions from session results."""
    best, gaps, positions = {}, {}, {}
    monaco = next((m for m in meetings if m.get("type") == "monaco"), None)
    if not monaco:
        return best, gaps, positions

    for s in monaco["sessions"]:
        if "Qualifying" not in s["type"]:
            continue
        rows = []
        for r in s.get("results") or []:
            t = best_quali_time(r)
            pos = r.get("position")
            dn = str(r.get("driver_number"))
            if t and pos and dn:
                rows.append((dn, pos, t))
        if not rows:
            continue
        pole = min(t for _, _, t in rows)
        for dn, pos, t in rows:
            best[dn] = t
            gaps[dn] = t - pole
            positions[dn] = pos
    return best, gaps, positions


def monaco_weekend_data(analysis, meetings):
    """Combined Monaco 2026 weekend: FP1–FP3 + Qualifying."""
    bests, gaps, poles = _fp_bests(analysis)
    quali_best, quali_gaps, quali_pos = monaco_quali_data(meetings)
    pole_base = (
        min(quali_best.values()) if quali_best
        else poles.get(3) or poles.get(2) or poles.get(1)
    )
    return {
        "fp_best": bests,
        "fp_gaps": gaps,
        "fp_poles": poles,
        "quali_best": quali_best,
        "quali_gaps": quali_gaps,
        "quali_positions": quali_pos,
        "pole_base": pole_base,
        "has_quali": bool(quali_best),
        "has_fp": bool(gaps.get(1) or gaps.get(2) or gaps.get(3)),
    }


def sector_scores(analysis):
    scores = defaultdict(float)
    for sector, sector_weight in (("s1", 0.35), ("s2", 0.40), ("s3", 0.25)):
        driver_weighted = {}
        for dn, info in analysis["driver"].items():
            pairs = [
                (s["best"], recency_weight(s["meeting"], s.get("session")))
                for s in info["sectors"][sector]
            ]
            if pairs:
                driver_weighted[dn] = weighted_avg(pairs)
        if not driver_weighted:
            continue
        ranked = sorted(driver_weighted.items(), key=lambda x: x[1])
        n = len(ranked)
        for rank, (dn, _) in enumerate(ranked):
            scores[dn] += sector_weight * (rank / max(n - 1, 1))
    return scores


def race_pace_scores(analysis, recent_only=False):
    pace = {}
    for dn, info in analysis["driver"].items():
        by_meeting = defaultdict(list)
        for l in info["laps"]:
            if "Race" in l["session"] and l["stdev"] < 8 and l["mean"] < 105:
                by_meeting[l["meeting"]].append(l["mean"])
        pairs = []
        for meeting, means in by_meeting.items():
            if not means:
                continue
            if recent_only and meeting_recency_index(meeting) < RECENT_FORM_MIN_INDEX:
                continue
            pairs.append((min(means), recency_weight(meeting)))
        if pairs:
            pace[dn] = weighted_avg(pairs)
    if not pace:
        return {}
    best = min(pace.values())
    return {dn: t - best for dn, t in pace.items()}


def monaco_practice_race_pace(analysis):
    """Long-run pace from FP2 and FP3 — recency-weighted (FP3 dominant)."""
    fp2, fp3 = {}, {}
    for dn, info in analysis["driver"].items():
        for lap in info["laps"]:
            if lap["meeting"] != "Monaco GP" or lap["stdev"] >= 6:
                continue
            if "Practice 2" in lap["session"]:
                fp2[dn] = lap["mean"]
            elif "Practice 3" in lap["session"]:
                fp3[dn] = lap["mean"]
    w2 = recency_weight("Monaco GP", "Practice Practice 2")
    w3 = recency_weight("Monaco GP", "Practice Practice 3")
    combined = {}
    for dn in set(fp2) | set(fp3):
        parts, weights = [], []
        if dn in fp2:
            parts.append(fp2[dn])
            weights.append(w2 * 0.35)
        if dn in fp3:
            parts.append(fp3[dn])
            weights.append(w3 * 0.65)
        combined[dn] = sum(p * w for p, w in zip(parts, weights)) / sum(weights)
    if not combined:
        return {}
    best = min(combined.values())
    return {dn: t - best for dn, t in combined.items()}


def dnf_penalty(analysis):
    counts, races = defaultdict(float), defaultdict(float)
    for r in analysis["session_results"]:
        dn = str(r["driver_number"])
        w = recency_weight(r.get("meeting", ""))
        races[dn] += w
        if r.get("dnf"):
            counts[dn] += w
    return {dn: 0.15 * (counts[dn] / races[dn]) for dn in races if races[dn]}


def quali_teammate_bonus(analysis):
    bonus = {}
    for dn, entries in analysis["quali_delta"].items():
        seen = {e["meeting"]: e["delta"] for e in entries}
        pairs = [(d, recency_weight(m)) for m, d in seen.items()]
        if pairs:
            bonus[dn] = weighted_avg(pairs)
    return bonus


def predict(data, history=None):
    drivers = data["drivers"]
    analysis = data["analysis"]
    meetings = data["meetings"]
    history = history if history is not None else load_history()
    has_history = bool(history)

    weekend = monaco_weekend_data(analysis, meetings)
    fp_best = weekend["fp_best"]
    fp_gaps = weekend["fp_gaps"]
    fp1_gaps = fp_gaps.get(1, {})
    fp2_gaps = fp_gaps.get(2, {})
    fp3_gaps = fp_gaps.get(3, {})
    quali_best = weekend["quali_best"]
    quali_gaps = weekend["quali_gaps"]
    quali_positions = weekend["quali_positions"]
    pole_lap_base = weekend["pole_base"] or 71.15
    has_monaco_fp = weekend["has_fp"]
    has_monaco_quali = weekend["has_quali"]

    street_gaps = quali_gaps_to_pole(meetings, street_only=True)
    all_gaps = quali_gaps_to_pole(meetings, street_only=False)
    sectors = sector_scores(analysis)
    race_pace = race_pace_scores(analysis)
    recent_pace = race_pace_scores(analysis, recent_only=True)
    fp_pace = monaco_practice_race_pace(analysis)
    dnf = dnf_penalty(analysis)
    tm_bonus = quali_teammate_bonus(analysis)

    hist_scale = hist_influence_scale(has_monaco_quali, has_monaco_fp)

    def fp_blend_key(dn):
        """FP1–FP3 combined gap — each session weighted by recency index."""
        parts, weights = [], []
        labels = {1: "Practice Practice 1", 2: "Practice Practice 2", 3: "Practice Practice 3"}
        for n in (1, 2, 3):
            if dn in fp_gaps.get(n, {}):
                w = recency_weight("Monaco GP", labels[n])
                parts.append(fp_gaps[n][dn] * w)
                weights.append(w)
        if not parts:
            return 99.0
        return sum(parts) / sum(weights)

    quali_composite = {}
    for dn in drivers:
        sg = weighted_avg(street_gaps.get(dn, []))
        og = weighted_avg(all_gaps.get(dn, []))
        sec = sectors.get(dn, 0.5)
        tb = tm_bonus.get(dn, 0.0)
        fp_k = fp_blend_key(dn) if has_monaco_fp else None
        if sg is None:
            sg = og if og is not None else 1.5
        if og is None:
            og = sg
        if fp_k is not None and fp_k < 90:
            quali_composite[dn] = 0.45 * fp_k + 0.15 * sg + 0.10 * og + 0.20 * sec + 0.10 * max(tb, 0)
        else:
            quali_composite[dn] = 0.45 * sg + 0.20 * og + 0.25 * sec + 0.10 * max(tb, 0)

    eligible = set(drivers.keys())
    if has_monaco_quali:
        eligible = set(quali_positions.keys())
    elif has_monaco_fp:
        eligible = {dn for dn in drivers if any(dn in fp_gaps.get(n, {}) for n in (1, 2, 3))}
    else:
        eligible = {dn for dn in drivers if len(all_gaps.get(dn, [])) >= 2} or eligible

    def quali_sort_key(dn):
        if has_monaco_quali and dn in quali_gaps:
            return quali_gaps[dn]
        ac = drivers[dn]["acronym"]
        fp_k = fp_blend_key(dn)
        hq = hist_quali_score(ac, history)
        hr = hist_race_score(ac, history) / 20.0
        bonus = hist_monaco_bonus(ac, history, hist_scale)
        recent_pairs = sorted(all_gaps.get(dn, []), key=lambda x: x[1], reverse=True)[:2]
        recent_q = weighted_avg(recent_pairs) if recent_pairs else quali_composite.get(dn, 1.5)
        if has_monaco_fp and has_history:
            return (
                0.45 * fp_k
                + 0.25 * recent_q
                + hist_scale * (0.20 * hq + 0.10 * hr)
                + 0.08 * quali_composite.get(dn, 1.5)
                - bonus
            )
        if has_monaco_fp:
            return 0.70 * fp_k + 0.30 * recent_q
        if has_history:
            return 0.45 * hq + 0.35 * hr + 0.20 * quali_composite.get(dn, 1.5) - bonus
        return quali_composite.get(dn, 99)

    if has_monaco_quali:
        quali_order = sorted(quali_positions.items(), key=lambda x: x[1])
    else:
        quali_order = [(dn, i) for i, (dn, _) in enumerate(
            sorted([(dn, quali_sort_key(dn)) for dn in eligible], key=lambda x: x[1]), 1
        )]

    quali_predictions = []
    for dn, grid_pos in quali_order:
        if dn not in drivers:
            continue
        info = drivers[dn]
        ac = info["acronym"]

        if has_monaco_quali and dn in quali_best:
            lap = quali_best[dn]
            conf = "HIGH"
            source = "observed"
        elif dn in fp_best.get(3, {}):
            lap = fp_best[3][dn]
            conf = "HIGH"
            source = "predicted"
        elif dn in fp_best.get(2, {}):
            lap = fp_best[2][dn]
            conf = "MEDIUM"
            source = "predicted"
        else:
            lap = pole_lap_base + quali_sort_key(dn)
            conf = "LOW"
            source = "predicted"

        n_fp = sum(1 for n in (1, 2, 3) if dn in fp_gaps.get(n, {}))
        if not has_monaco_quali:
            conf = "HIGH" if n_fp >= 3 else "MEDIUM" if n_fp >= 2 else conf
        hist_note = hist_summary(ac, history)

        quali_predictions.append({
            "position": grid_pos,
            "driver_number": int(dn),
            "acronym": ac,
            "full_name": info["full_name"],
            "team": info["team"],
            "team_color": TEAM_COLORS.get(info["team"], "#FFFFFF"),
            "predicted_lap_time": round(lap, 3),
            "gap_to_pole": round(lap - pole_lap_base, 3),
            "confidence": conf,
            "source": source,
            "monaco_fp1_gap": round(fp1_gaps[dn], 3) if dn in fp1_gaps else None,
            "monaco_fp2_gap": round(fp2_gaps[dn], 3) if dn in fp2_gaps else None,
            "monaco_fp3_gap": round(fp3_gaps[dn], 3) if dn in fp3_gaps else None,
            "monaco_quali_gap": round(quali_gaps[dn], 3) if dn in quali_gaps else None,
            "monaco_history": hist_note,
        })

    combined_pace = {}
    for dn in eligible:
        rp = race_pace.get(dn, 1.2)
        rrecent = recent_pace.get(dn, rp)
        fp = fp_pace.get(dn, 0)
        if has_monaco_quali and fp_pace:
            combined_pace[dn] = 0.45 * fp + 0.40 * rrecent + 0.15 * rp
        elif fp_pace:
            combined_pace[dn] = 0.50 * fp + 0.35 * rrecent + 0.15 * rp
        elif recent_pace:
            combined_pace[dn] = 0.75 * rrecent + 0.25 * rp
        else:
            combined_pace[dn] = rp

    pace_rank = {}
    if combined_pace:
        for rank, (dn, _) in enumerate(sorted(combined_pace.items(), key=lambda x: x[1])):
            pace_rank[dn] = rank

    # Historical Monaco race rank (lower finish avg = better)
    hist_race_by_dn = {
        dn: hist_race_score(drivers[dn]["acronym"], history) for dn in eligible
    }
    hist_race_rank = {}
    if hist_race_by_dn:
        for rank, (dn, _) in enumerate(sorted(hist_race_by_dn.items(), key=lambda x: x[1])):
            hist_race_rank[dn] = rank

    race_composite = {}
    for dn in eligible:
        ac = drivers[dn]["acronym"]
        qpos = next((p["position"] for p in quali_predictions if p["driver_number"] == int(dn)), 20)
        pr = pace_rank.get(dn, 15)
        hr = hist_race_rank.get(dn, 15)
        risk = dnf.get(dn, 0)
        win_bonus = hist_monaco_bonus(ac, history, hist_scale)
        if has_monaco_quali:
            race_composite[dn] = (
                0.86 * (qpos - 1)
                + 0.10 * pr
                + hist_scale * 0.08 * hr
                + 0.04 * (risk * 20)
                - win_bonus
            )
        else:
            race_composite[dn] = (
                0.68 * (qpos - 1)
                + 0.18 * pr
                + hist_scale * 0.10 * hr
                + 0.04 * (risk * 20)
                - win_bonus
            )

    race_ranked = sorted(race_composite.items(), key=lambda x: x[1])
    race_predictions = []
    for pos, (dn, _) in enumerate(race_ranked, 1):
        info = drivers[dn]
        rp = combined_pace.get(dn, 1.2)
        qpos = next((p["position"] for p in quali_predictions if p["driver_number"] == int(dn)), pos)
        n_fp = sum(1 for n in (1, 2, 3) if dn in fp_gaps.get(n, {}))
        conf = "HIGH" if (has_monaco_quali or n_fp >= 3) and dn in race_pace else "MEDIUM" if n_fp >= 2 else "LOW"
        race_predictions.append({
            "position": pos,
            "grid_position": qpos,
            "driver_number": int(dn),
            "acronym": info["acronym"],
            "full_name": info["full_name"],
            "team": info["team"],
            "team_color": TEAM_COLORS.get(info["team"], "#FFFFFF"),
            "predicted_avg_lap_time": round(MONACO_RACE_PACE_BASE + rp, 3),
            "gap_to_leader": round(rp, 3),
            "confidence": conf,
            "monaco_history": hist_summary(info["acronym"], history),
        })

    if race_predictions:
        leader_lap = race_predictions[0]["predicted_avg_lap_time"]
        for r in race_predictions:
            r["gap_to_leader"] = round(r["predicted_avg_lap_time"] - leader_lap, 3)

    return {
        "generated": datetime.utcnow().isoformat(),
        "event": "Monaco Grand Prix 2026",
        "data_source": "analysis_raw.json + Monaco FP1–FP3 + Qualifying + history 2023–2025",
        "monaco_fp_included": has_monaco_fp,
        "monaco_quali_included": has_monaco_quali,
        "monaco_history_included": has_history,
        "monaco_pole_base": round(pole_lap_base, 3) if pole_lap_base else None,
        "methodology": {
            "qualifying": (
                "Observed Monaco 2026 qualifying results (actual grid + lap times)."
                if has_monaco_quali
                else "35% FP blend (FP3-heavy) + 25% Monaco history + 12% race history + form/history bonus."
            ),
            "race": (
                "86% observed grid + 10% recent pace (FP3 + last 3 GPs) + "
                f"{round(hist_scale * 8)}% scaled Monaco history + 4% incident risk"
                if has_monaco_quali
                else "68% grid + 18% recent pace + scaled history + incident risk"
            ),
            "recency": (
                f"2026 sessions: weight={RECENCY_DECAY}^index (Quali≈{RECENCY_DECAY**8:.0f}×, "
                f"FP3≈{RECENCY_DECAY**7:.0f}×, Canada≈{RECENCY_DECAY**4:.0f}×). "
                f"Recent form uses Japan–Canada only. Prior Monaco history scaled to "
                f"{round(hist_scale * 100)}% when 2026 data available."
            ),
            "lap_time_note": (
                "Quali lap times from observed Monaco 2026 qualifying."
                if has_monaco_quali
                else "Quali lap times from FP3/FP2 bests until qualifying available."
            ),
        },
        "qualifying": quali_predictions,
        "race": race_predictions,
    }


def main():
    if not DATA_PATH.exists():
        raise SystemExit(f"Missing {DATA_PATH}. Run scripts/fetch_and_analyze.py first.")
    if not HISTORY_PATH.exists():
        print("Monaco history missing — run scripts/fetch_monaco_history.py", file=__import__("sys").stderr)
    predictions = predict(load_data(), load_history())
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_PATH, "w") as f:
        json.dump(predictions, f, indent=2)
    print(f"Wrote {OUT_PATH}")
    print(f"  Monaco FP included:   {predictions['monaco_fp_included']}")
    print(f"  Monaco Quali included:{predictions['monaco_quali_included']}")
    if predictions["monaco_pole_base"]:
        print(f"  Pole lap base:        {predictions['monaco_pole_base']:.3f}s")
    print(f"  Qualifying pole:    {predictions['qualifying'][0]['acronym']} {predictions['qualifying'][0]['predicted_lap_time']:.3f}s")
    print(f"  Race winner:        {predictions['race'][0]['acronym']}")


if __name__ == "__main__":
    main()
