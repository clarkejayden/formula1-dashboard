#!/usr/bin/env python3
"""Walk-forward backtest of driver-form settings; writes the chosen settings to data/form_params.json.

For each test round, forecasts use only meetings before that round:
  1. half_life and shrink_k  -> chosen on pre-weekend rank accuracy (Spearman)
  2. grid_alpha              -> chosen on during-weekend rank accuracy (grid + form)
  3. sigma per forecast type -> chosen on winner log loss (calibration)
Step 1 keeps every setting within one standard error of the best, then picks the one closest
to PREFERRED_HALF_LIFE (a 3-5 race form window); the backtest alone cannot separate them.
"""

import json
import math
import statistics
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from f1_utils import monte_carlo_win_probabilities  # noqa: E402
from form_model import PARAMS_PATH, collect_events, driver_form  # noqa: E402
from predict_calendar import active_drivers, load_season, meeting_by_round, session_by_name  # noqa: E402

TEST_ROUNDS = range(4, 18)
INF = float("inf")
HALF_LIVES = [1.0, 1.5, 2.0, 3.0, 5.0, INF]
SHRINK_KS = [0.5, 1.0, 2.0, 4.0]
ALPHAS = [0.5, 0.6, 0.7, 0.75, 0.8, 0.85, 0.9, 0.95, 1.0]
SIGMAS = [0.5, 0.75, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0]
PREFERRED_HALF_LIFE = 3.0
BACKTEST_SIMS = 4000
PROB_FLOOR = 0.005
OLD_DECAY_HALF_LIFE = math.log(2) / math.log(1.65)


def spearman(pred_scores, actual_pos):
    common = [d for d in pred_scores if d in actual_pos]
    if len(common) < 5:
        return None

    def ranks(values):
        order = sorted(range(len(values)), key=lambda i: values[i])
        r = [0.0] * len(values)
        for rank, i in enumerate(order, 1):
            r[i] = rank
        return r

    a = ranks([pred_scores[d] for d in common])
    b = ranks([actual_pos[d] for d in common])
    n = len(common)
    return 1 - 6 * sum((x - y) ** 2 for x, y in zip(a, b)) / (n * (n * n - 1))


def summarize(values):
    vals = [v for v in values if v is not None]
    mean = statistics.mean(vals)
    se = statistics.stdev(vals) / math.sqrt(len(vals)) if len(vals) > 1 else 0.0
    return mean, se


def build_cases(season):
    cases = []
    for rnd in TEST_ROUNDS:
        meeting = meeting_by_round(season, rnd)
        race = session_by_name(meeting, "Race") if meeting else None
        quali = session_by_name(meeting, "Qualifying") if meeting else None
        if not race or not race.get("results"):
            continue
        actual = {str(r["driver_number"]): r["position"] for r in race["results"]}
        winner = next(str(r["driver_number"]) for r in race["results"] if r["position"] == 1)
        grid = {str(r["driver_number"]): r["position"] for r in (quali or {}).get("results", [])}
        cases.append({
            "round": rnd,
            "actual": actual,
            "winner": winner,
            "grid": grid,
            "pre_drivers": active_drivers(season, rnd),
            "events": collect_events(season, rnd, "Race"),
        })
    return cases


def pre_scores(season, case, h, k):
    return driver_form(season, case["round"], case["pre_drivers"], "Race", h, k, case["events"])


def weekend_scores(season, case, h, k, alpha):
    drivers = set(case["grid"])
    form = driver_form(season, case["round"], drivers, "Race", h, k, case["events"])
    return {d: alpha * case["grid"][d] + (1 - alpha) * form[d] for d in drivers}


def winner_log_loss(scores, winner, sigma):
    probs = monte_carlo_win_probabilities(scores, n_sims=BACKTEST_SIMS, sigma=sigma)
    return -math.log(max(probs.get(winner, 0.0), PROB_FLOOR))


def one_se_pick(results, conservative_key):
    """results: {setting: (mean, se)}; pick the most conservative setting within one SE of the best."""
    best_setting = max(results, key=lambda s: results[s][0])
    best_mean, best_se = results[best_setting]
    eligible = [s for s, (m, _) in results.items() if m >= best_mean - best_se]
    return max(eligible, key=conservative_key), best_setting


def fmt_h(h):
    return "inf" if h == INF else f"{h:g}"


def main():
    season = load_season()
    cases = build_cases(season)
    print(f"Backtesting {len(cases)} races: rounds {cases[0]['round']}–{cases[-1]['round']}\n")

    # Stage 1: half-life and shrinkage on pre-weekend ranking
    stage1 = {}
    for h in HALF_LIVES:
        for k in SHRINK_KS:
            stage1[(h, k)] = summarize([spearman(pre_scores(season, c, h, k), c["actual"]) for c in cases])
    (h_pick, k_pick), (h_best, k_best) = one_se_pick(
        stage1,
        conservative_key=lambda s: (-abs(math.log(s[0] / PREFERRED_HALF_LIFE)) if s[0] != INF else -INF, s[1]),
    )

    print("Stage 1 — pre-weekend Spearman (mean ± SE)")
    print("  h \\ k  " + "".join(f"{k:>14g}" for k in SHRINK_KS))
    for h in HALF_LIVES:
        row = "".join(f"{stage1[(h, k)][0]:>9.3f}±{stage1[(h, k)][1]:.3f}" for k in SHRINK_KS)
        print(f"  {fmt_h(h):>6}  {row}")
    print(
        f"  best: h={fmt_h(h_best)}, k={k_best:g}  ->  chosen (within 1 SE, closest to "
        f"h={PREFERRED_HALF_LIFE:g}): h={fmt_h(h_pick)}, k={k_pick:g}\n"
    )

    # Stage 2: grid weight on during-weekend ranking
    stage2 = {
        a: summarize([spearman(weekend_scores(season, c, h_pick, k_pick, a), c["actual"]) for c in cases])
        for a in ALPHAS
    }
    alpha_best = max(stage2, key=lambda a: stage2[a][0])
    alpha_pick = alpha_best
    print("Stage 2 — during-weekend Spearman by grid weight alpha")
    for a in ALPHAS:
        print(f"  alpha={a:<5g} {stage2[a][0]:.3f} ± {stage2[a][1]:.3f}")
    print(f"  chosen (best mean): alpha={alpha_pick:g}\n")

    # Stage 3: sigma per forecast type on winner log loss
    pre_cache = [pre_scores(season, c, h_pick, k_pick) for c in cases]
    wk_cache = [weekend_scores(season, c, h_pick, k_pick, alpha_pick) for c in cases]
    stage3_pre = {s: statistics.mean(winner_log_loss(sc, c["winner"], s) for sc, c in zip(pre_cache, cases)) for s in SIGMAS}
    stage3_wk = {s: statistics.mean(winner_log_loss(sc, c["winner"], s) for sc, c in zip(wk_cache, cases)) for s in SIGMAS}
    sigma_pre = min(stage3_pre, key=stage3_pre.get)
    sigma_wk = min(stage3_wk, key=stage3_wk.get)
    uniform_ll = math.log(22)
    print("Stage 3 — winner log loss by sigma (lower is better; uniform guess = %.3f)" % uniform_ll)
    for s in SIGMAS:
        print(f"  sigma={s:<4g} pre-weekend {stage3_pre[s]:.3f}   during-weekend {stage3_wk[s]:.3f}")
    print(f"  chosen: sigma_pre_weekend={sigma_pre:g}, sigma_weekend={sigma_wk:g}\n")

    # Comparison with the old settings (decay 1.65 ≈ half-life 1.38, no shrinkage, alpha 0.85)
    old_pre = summarize([spearman(pre_scores(season, c, OLD_DECAY_HALF_LIFE, 0.0), c["actual"]) for c in cases])
    grid_only = stage2[1.0]
    new_pre, new_wk = stage1[(h_pick, k_pick)], stage2[alpha_pick]
    print("Comparison (Spearman, mean ± SE)")
    print(f"  pre-weekend   old recency (h≈1.38, no shrink): {old_pre[0]:.3f} ± {old_pre[1]:.3f}")
    print(f"  pre-weekend   chosen:                         {new_pre[0]:.3f} ± {new_pre[1]:.3f}")
    print(f"  weekend       grid only:                      {grid_only[0]:.3f} ± {grid_only[1]:.3f}")
    print(f"  weekend       chosen grid + form:             {new_wk[0]:.3f} ± {new_wk[1]:.3f}")

    params = {
        "half_life": None if h_pick == INF else h_pick,
        "shrink_k": k_pick,
        "grid_alpha": alpha_pick,
        "sigma_pre_weekend": sigma_pre,
        "sigma_weekend": sigma_wk,
        "backtest": {
            "generated": datetime.utcnow().isoformat(),
            "test_rounds": [c["round"] for c in cases],
            "pre_weekend_spearman": round(new_pre[0], 4),
            "weekend_spearman": round(new_wk[0], 4),
            "pre_weekend_log_loss": round(stage3_pre[sigma_pre], 4),
            "weekend_log_loss": round(stage3_wk[sigma_wk], 4),
        },
    }
    with open(PARAMS_PATH, "w") as f:
        json.dump(params, f, indent=2)
    print(f"\nWrote {PARAMS_PATH}")


if __name__ == "__main__":
    main()
