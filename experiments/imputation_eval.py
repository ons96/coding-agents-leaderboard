#!/usr/bin/env python3
"""Imputation methods for sparse benchmark matrices (task-board issue #330).

Compares three ways of filling a missing (model x benchmark) cell:

  1. `mean`          - benchmark mean. The implicit baseline every leaderboard
                       uses when it averages "available" scores.
  2. `twoway`        - additive model effect + benchmark effect, fitted by
                       alternating least squares with ridge shrinkage on both
                       effects. This is the "Bayesian shrinkage / partial
                       pooling" arm. The two effects get *separate* penalty
                       strengths, because they are fitted on very different
                       sample sizes (median 11 observations per model, 270 per
                       benchmark), and both strengths are selected by inner
                       cross-validation on the training split of each seed.
  3. `bt`            - Bradley-Terry latent strength fitted on within-benchmark
                       pairwise comparisons (higher score beats lower), then
                       linearly calibrated back onto each benchmark's scale.
                       This is the "pairwise ranking" arm.

Evaluation masks a random 20% of *observed* cells, refits each method on the
rest, and scores the held-out cells. Rank recovery is measured separately on
models that are well covered, because that is the decision the leaderboard
actually needs: does the imputation preserve the order?

Hyper-parameter protocol (why the verdict does not rest on a guessed value):

  * The outer split is the evaluation split. It is never used to choose
    anything.
  * For each outer training split, the two-way penalties are chosen by an
    inner split of that training data (20% of its observed cells held out,
    averaged over INNER_FOLDS reruns), with a coordinate search over
    LAM_MODEL_GRID and LAM_BENCH_GRID, two sweeps.
  * `twoway2` keeps the original guessed setting (lambda = 2.0 for both
    effects) so the tuned and untuned arms can be compared directly.
  * A sensitivity surface over the whole grid is reported as a *diagnostic*
    on the outer held-out cells. It is never used for selection; it exists to
    show whether the penalty matters at all.

Stdlib only, no network. Run from the repo root:

    python3 experiments/imputation_eval.py
    python3 experiments/imputation_eval.py --seeds 5 --json out.json
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import statistics
from pathlib import Path

DATA = Path("data/artificial_analysis_intelligence_index_full.csv")

# Capability benchmarks only: no prices, parameters, throughput, estimate or
# Elo columns, because those are not on a comparable 0-100 performance scale.
BENCHMARKS = [
    "hle",
    "gpqa",
    "critpt",
    "lcr",
    "ifbench",
    "tau2",
    "terminalbenchHard",
    "mmluPro",
    "livecodebench",
    "gdpval",
    "mmmuPro",
    "automationBenchPartialScore",
    "gdpPdfAllPass",
    "terminalBench40",
    "terminalBench41",
    "aime25",
    "scicode",
    "terminalBench21",
    "tauBanking",
    "math500",
    "hleDiamond",
    "omniscience",
    "terminalBenchScience",
    "frontierCode20",
    "globalMmluLiteScore",
    "frontierCode",
    "analystAgent",
    "enterpriseOpsGym",
    "harveyLab",
    "itbenchSre",
    "frontierphysics",
]

MIN_BENCHMARKS_PER_MODEL = 3
WELL_COVERED = 8

# Penalty grids. Units are pseudo-observations: the effect is divided by
# (n_observed + lambda), so lambda is directly comparable to the count of cells
# the effect is fitted from.
LAM_MODEL_GRID = (0.0, 0.1, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0)
LAM_BENCH_GRID = (0.0, 0.1, 0.5, 1.0, 2.0, 4.0, 16.0, 64.0, 256.0, 1024.0)
INNER_FOLDS = 2
TUNE_SWEEPS = 2
TUNE_START = (2.0, 64.0)


def _num(value: str):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def load_matrix(path: Path):
    """Return (models, present, stats) for the curated benchmark columns."""
    if not path.exists():
        raise SystemExit(f"missing data file: {path}")
    rows = list(csv.DictReader(path.open(newline="", encoding="utf-8")))

    models, present = [], []
    for row in rows:
        values = {b: _num(row.get(b, "")) for b in BENCHMARKS}
        values = {b: v for b, v in values.items() if v is not None}
        if len(values) < MIN_BENCHMARKS_PER_MODEL:
            continue
        models.append(row.get("name") or row.get("shortName") or row.get("slug"))
        present.append(values)

    # Per-benchmark centre and spread over all cells, used to z-score the matrix
    # so benchmarks on different scales are comparable.
    stats = {}
    for b in BENCHMARKS:
        col = [p[b] for p in present if b in p]
        if len(col) >= 20:
            stats[b] = (statistics.fmean(col), statistics.pstdev(col) or 1.0)

    full = []
    for p in present:
        full.append({b: (v - stats[b][0]) / stats[b][1] for b, v in p.items() if b in stats})
    keep = [i for i, row in enumerate(full) if len(row) >= MIN_BENCHMARKS_PER_MODEL]
    return [models[i] for i in keep], [full[i] for i in keep], stats


def cells(present):
    return [(i, b) for i, row in enumerate(present) for b in row]


def split(present, rng, fraction=0.2):
    """Mask `fraction` of observed cells, guaranteeing one per non-tiny benchmark."""
    pool = cells(present)
    rng.shuffle(pool)
    target = max(1, int(len(pool) * fraction))
    held = pool[:target]

    train = [dict(row) for row in present]
    for i, b in held:
        train[i].pop(b, None)

    # Do not leave a benchmark with no training signal at all.
    for i, b in held:
        if not any(b in row for row in train):
            train[i][b] = present[i][b]
    held = [(i, b) for i, b in held if b not in train[i]]
    return train, held


class MeanImputer:
    name = "mean"

    def fit(self, train):
        cols = {b: [row[b] for row in train if b in row] for b in BENCHMARKS}
        self.mu = {b: (statistics.fmean(v) if v else 0.0) for b, v in cols.items()}
        return self

    def predict(self, i, b):
        return self.mu.get(b, 0.0)


class TwoWayImputer:
    """x_ij ~ mu + a_i + b_j with separate ridge shrinkage on each effect.

    `lam_model` is fitted against the ~11 cells a model has; `lam_bench` against
    the ~270 cells a benchmark has. Using one lambda for both applies wildly
    different effective shrinkage to the two effects, which is why the original
    single-lambda run was not really testing "Bayesian shrinkage" at a chosen
    strength.
    """

    name = "twoway"

    def __init__(self, lam_model=2.0, lam_bench=2.0, iterations=40):
        self.lam_model = lam_model
        self.lam_bench = lam_bench
        self.iterations = iterations

    def fit(self, train):
        observed = [row[b] for row in train for b in row]
        mu = statistics.fmean(observed) if observed else 0.0
        n = len(train)
        a = [0.0] * n
        b_eff = {b: 0.0 for b in BENCHMARKS}
        for _ in range(self.iterations):
            for i, row in enumerate(train):
                resid = [row[k] - mu - b_eff[k] for k in row]
                a[i] = sum(resid) / (len(resid) + self.lam_model) if resid else 0.0
            for bench in BENCHMARKS:
                resid = [row[bench] - mu - a[i] for i, row in enumerate(train) if bench in row]
                if resid:
                    b_eff[bench] = sum(resid) / (len(resid) + self.lam_bench)
        self.mu, self.a, self.b = mu, a, b_eff
        return self

    def predict(self, i, b):
        return self.mu + self.a[i] + self.b.get(b, 0.0)


class BradleyTerryImputer:
    """Latent strength from pairwise wins, calibrated per benchmark."""

    name = "bt"

    def __init__(self, iterations=200, lam=1.0):
        self.iterations = iterations
        self.lam = lam

    def _pairs(self, train):
        pairs = {}
        for bench in BENCHMARKS:
            seen = [(i, row[bench]) for i, row in enumerate(train) if bench in row]
            for x in range(len(seen)):
                i, si = seen[x]
                for y in range(x + 1, len(seen)):
                    j, sj = seen[y]
                    if si == sj:
                        continue
                    key = (i, j) if si > sj else (j, i)
                    pairs[key] = pairs.get(key, 0) + 1
        return pairs

    def fit(self, train):
        n = len(train)
        pairs = self._pairs(train)
        wins = [0.0] * n
        for (i, _j), count in pairs.items():
            wins[i] += count

        theta = [0.0] * n
        for _ in range(self.iterations):
            grad = list(wins)
            hess = [0.0] * n
            for (i, j), count in pairs.items():
                p = 1.0 / (1.0 + math.exp(-(theta[i] - theta[j])))
                # (i, j) is ordered winner-first, so i's expected wins are
                # count*p and j's are count*(1-p).
                grad[i] -= count * p
                grad[j] -= count * (1.0 - p)
                hess[i] += count * p * (1.0 - p)
                hess[j] += count * p * (1.0 - p)
            # Ridge keeps the fit finite for models that never lost.
            for i in range(n):
                grad[i] -= self.lam * theta[i]
                hess[i] += self.lam
            moved = 0.0
            for i in range(n):
                if hess[i] > 1e-9:
                    step = grad[i] / hess[i]
                    step = max(-0.5, min(0.5, step))
                    theta[i] += step
                    moved = max(moved, abs(step))
            if moved < 1e-6:
                break

        mean_theta = statistics.fmean(theta)
        theta = [t - mean_theta for t in theta]

        # Per-benchmark least-squares calibration back onto the z scale.
        self.cal = {}
        for bench in BENCHMARKS:
            pts = [(theta[i], row[bench]) for i, row in enumerate(train) if bench in row]
            if len(pts) < 3:
                cols = [row[bench] for row in train if bench in row]
                self.cal[bench] = (0.0, statistics.fmean(cols) if cols else 0.0)
                continue
            mx = statistics.fmean(p[0] for p in pts)
            my = statistics.fmean(p[1] for p in pts)
            var = sum((p[0] - mx) ** 2 for p in pts)
            slope = (sum((p[0] - mx) * (p[1] - my) for p in pts) / var) if var > 1e-12 else 0.0
            self.cal[bench] = (slope, my - slope * mx)
        self.theta = theta
        return self

    def predict(self, i, b):
        slope, intercept = self.cal.get(b, (0.0, 0.0))
        return slope * self.theta[i] + intercept


def mae_of(model, truth, held):
    return statistics.fmean(abs(model.predict(i, b) - truth[i][b]) for i, b in held)


def inner_score(train, seed, lam_model, lam_bench, folds=INNER_FOLDS):
    """Mean held-out MAE of a penalty pair on an inner split of `train`."""
    scores = []
    for fold in range(folds):
        sub_train, sub_held = split(train, random.Random(f"inner|{seed}|{fold}"))
        model = TwoWayImputer(lam_model, lam_bench).fit(sub_train)
        scores.append(mae_of(model, train, sub_held))
    return statistics.fmean(scores)


def tune_twoway(train, seed):
    """Coordinate search for (lam_model, lam_bench) on the training split only."""
    lam_model, lam_bench = TUNE_START
    best = inner_score(train, seed, lam_model, lam_bench)
    path = []
    for sweep in range(TUNE_SWEEPS):
        for which, grid in (("model", LAM_MODEL_GRID), ("bench", LAM_BENCH_GRID)):
            scores = {}
            for value in grid:
                if which == "model":
                    scores[value] = inner_score(train, seed, value, lam_bench)
                else:
                    scores[value] = inner_score(train, seed, lam_model, value)
            pick = min(scores, key=scores.get)
            if which == "model":
                lam_model = pick
            else:
                lam_bench = pick
            best = scores[pick]
            path.append(
                {
                    "sweep": sweep,
                    "term": which,
                    "scores": {str(k): round(v, 4) for k, v in scores.items()},
                    "picked": pick,
                }
            )
    return {"lam_model": lam_model, "lam_bench": lam_bench, "inner_mae": round(best, 4), "path": path}


def sensitivity_surface(train, truth, held):
    """Outer held-out MAE for every penalty pair. Diagnostic only, never used
    for selection."""
    out = {}
    for lam_model in LAM_MODEL_GRID:
        for lam_bench in LAM_BENCH_GRID:
            model = TwoWayImputer(lam_model, lam_bench).fit(train)
            out[f"{lam_model}|{lam_bench}"] = round(mae_of(model, truth, held), 4)
    return out


def spearman(a, b):
    def ranks(xs):
        order = sorted(range(len(xs)), key=lambda k: xs[k])
        out = [0.0] * len(xs)
        k = 0
        while k < len(order):
            m = k
            while m + 1 < len(order) and xs[order[m + 1]] == xs[order[k]]:
                m += 1
            avg = (k + m) / 2.0 + 1.0
            for t in range(k, m + 1):
                out[order[t]] = avg
            k = m + 1
        return out

    ra, rb = ranks(a), ranks(b)
    ma, mb = statistics.fmean(ra), statistics.fmean(rb)
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    den = math.sqrt(sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb))
    return num / den if den else 0.0


ARMS = ("mean", "twoway2", "twoway_tuned", "bt")


def evaluate(present, seeds):
    truth_score = [statistics.fmean(row.values()) for row in present]
    eligible = [i for i, row in enumerate(present) if len(row) >= WELL_COVERED]

    results = {name: {"mae": [], "rmse": [], "spearman": [], "top10": []} for name in ARMS}
    selections = []
    surface_folds = []
    held_count = 0

    for seed in range(seeds):
        rng = random.Random(seed)
        train, held = split(present, rng)
        held_count = len(held)

        tuned = tune_twoway(train, seed)
        selections.append({"seed": seed, **{k: tuned[k] for k in ("lam_model", "lam_bench", "inner_mae")}})
        surface_folds.append(sensitivity_surface(train, present, held))

        models = {
            "mean": MeanImputer().fit(train),
            "twoway2": TwoWayImputer(2.0, 2.0).fit(train),
            "twoway_tuned": TwoWayImputer(tuned["lam_model"], tuned["lam_bench"]).fit(train),
            "bt": BradleyTerryImputer().fit(train),
        }

        for name, model in models.items():
            errs = [model.predict(i, b) - present[i][b] for i, b in held]
            results[name]["mae"].append(statistics.fmean(abs(e) for e in errs))
            results[name]["rmse"].append(math.sqrt(statistics.fmean(e * e for e in errs)))

            pred_score = []
            for i, row in enumerate(train):
                vals = [row[b] if b in row else model.predict(i, b) for b in BENCHMARKS]
                pred_score.append(statistics.fmean(vals))

            pred = [pred_score[i] for i in eligible]
            truth = [truth_score[i] for i in eligible]
            results[name]["spearman"].append(spearman(pred, truth))
            top_pred = {i for i in sorted(eligible, key=lambda k: -pred_score[k])[:10]}
            top_truth = {i for i in sorted(eligible, key=lambda k: -truth_score[k])[:10]}
            results[name]["top10"].append(len(top_pred & top_truth))

    summary = {}
    for name, r in results.items():
        summary[name] = {
            "mae_z": round(statistics.fmean(r["mae"]), 4),
            "mae_sd": round(statistics.pstdev(r["mae"]), 4),
            "rmse_z": round(statistics.fmean(r["rmse"]), 4),
            "spearman": round(statistics.fmean(r["spearman"]), 4),
            "spearman_sd": round(statistics.pstdev(r["spearman"]), 4),
            "top10_overlap": round(statistics.fmean(r["top10"]), 2),
        }

    keys = surface_folds[0].keys()
    surface = {k: round(statistics.fmean(f[k] for f in surface_folds), 4) for k in keys}
    best_key = min(surface, key=surface.get)
    return summary, held_count, len(eligible), selections, surface, best_key


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=5)
    ap.add_argument("--json", type=Path)
    args = ap.parse_args()

    models, present, stats = load_matrix(DATA)
    total_cells = len(models) * len(stats)
    observed = sum(len(row) for row in present)
    summary, held, eligible, selections, surface, best_key = evaluate(present, args.seeds)

    coverage = sorted(
        ((b, sum(1 for row in present if b in row)) for b in stats), key=lambda x: -x[1]
    )

    payload = {
        "models": len(models),
        "benchmarks": len(stats),
        "cell_coverage": round(observed / total_cells, 4),
        "held_out_per_seed": held,
        "rank_eligible_models": eligible,
        "seeds": args.seeds,
        "methods": summary,
        "twoway_lam_selection": selections,
        "twoway_surface_outer_mae": surface,
        "twoway_surface_best": best_key,
        "lam_model_grid": list(LAM_MODEL_GRID),
        "lam_bench_grid": list(LAM_BENCH_GRID),
        "benchmark_coverage": {b: n for b, n in coverage},
    }

    print(f"models={len(models)} benchmarks={len(stats)} "
          f"observed/possible={observed}/{total_cells} ({observed / total_cells:.1%})")
    print(f"held-out cells per seed={held}; rank-eligible models (>= {WELL_COVERED} benchmarks)={eligible}")
    print()
    print(f"{'method':13} {'MAE(z)':>8} {'sd':>7} {'RMSE(z)':>8} {'Spearman':>9} {'sd':>7} {'top10':>7}")
    for name, s in summary.items():
        print(f"{name:13} {s['mae_z']:8.4f} {s['mae_sd']:7.4f} "
              f"{s['rmse_z']:8.4f} {s['spearman']:9.4f} {s['spearman_sd']:7.4f} "
              f"{s['top10_overlap']:6.2f}/10")

    print("\ntwo-way penalties chosen by inner CV (training data only):")
    for s in selections:
        print(f"  seed {s['seed']}: lam_model={s['lam_model']:<5} lam_bench={s['lam_bench']:<7} "
              f"inner_mae={s['inner_mae']:.4f}")

    print("\nsensitivity of outer MAE to the penalty pair (diagnostic, not used for selection):")
    lam_models = sorted({float(k.split("|")[0]) for k in surface})
    lam_benches = sorted({float(k.split("|")[1]) for k in surface})
    print("  lam_m\\lam_b " + "".join(f"{b:>9g}" for b in lam_benches))
    for a in lam_models:
        row = "".join(f"{surface[f'{a}|{b}']:9.4f}" for b in lam_benches)
        print(f"  {a:>11.1f} " + row)
    print(f"  best on outer split: {best_key.replace('|', ' / ')} -> {surface[best_key]:.4f} "
          f"(original guess 2|2 -> {summary['twoway2']['mae_z']:.4f})")
    print(f"  no-shrinkage endpoint 0|0 -> {surface['0.0|0.0']:.4f}")

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(payload, indent=2) + "\n")
        print(f"\nwrote {args.json}")


if __name__ == "__main__":
    main()
