# Imputation methods for sparse benchmark matrices

Task: task-board #330 — "Evaluate Bradley-Terry pairwise ranking vs Bayesian
shrinkage for sparse-benchmark imputation".

Status: experiment complete, reproducible locally. The two-way shrinkage term is
selected by nested cross-validation, not guessed.
Harness: `experiments/imputation_eval.py` (stdlib only, no network).
Raw numbers: `experiments/results/imputation_eval.json`.

Note: the tables below are the 2026-11-29 snapshot (734 models, 37.9% coverage)
and are what the committed JSON contains. Re-running the same command on the
2026-12-02 data refresh (738 models, 37.9% coverage, 622 rank-eligible) leaves
the verdict unchanged: the best penalty is still `0 | 0`, tuned two-way MAE
0.4154 vs BT 0.4022, and observed-only mean still ranks the full table best
(0.9726 vs 0.8961 for the tuned two-way). Only BT's margin over the tuned arm
moves, from 3.4% to 3.2%.

## Why this matters here

The leaderboard matrix is mostly empty. Of the 734 models with at least three
curated capability scores, only **37.9%** of the model x benchmark cells are
observed (8,633 of 22,754). Coverage per benchmark runs from 89.3% (`hle`) down
to 5.3% (`frontierphysics`).

Artificial Analysis's own `intelligenceIndex` exists for just **158 of 768**
rows, and `intelligenceIndexIsEstimated` is `false` for every one of them — AA
omits rather than imputes. So any "best model" claim built on the aggregate is a
claim about the 21% of models that happen to be fully evaluated.

Scope note: #330 is labelled `project:llm-leaderboard`, whose README says it was
superseded by `llm-leaderboard-aggregate`. The experiment therefore runs on the
public AA corpus in `coding-agents-leaderboard`
(`data/artificial_analysis_intelligence_index_full.csv`), which carries the same
per-benchmark sparsity. The harness reads any CSV with the same column names, so
it drops into the aggregate repo unchanged.

## Methods compared

All scores are z-scored per benchmark first, so benchmarks on different scales
are comparable.

| Arm | What it does | Why it is in the comparison |
|---|---|---|
| `mean` | benchmark mean for the missing cell | the implicit baseline behind "average available scores" |
| `twoway2` | `x_ij = mu + a_i + b_j` fitted by alternating least squares, with one ridge term `lambda = 2.0` applied to both effects | the original run, kept as the "guessed penalty" control |
| `twoway_tuned` | same model, but separate penalties `lambda_model` and `lambda_bench`, both chosen per seed by inner cross-validation | the Bayesian-shrinkage arm at a defensible strength |
| `bt` | Bradley-Terry latent strength fitted on within-benchmark pairwise wins, then linearly calibrated per benchmark | the pairwise-ranking arm: uses only order, not magnitude |

Protocol: 5 seeds. Each seed masks a random **20%** of observed cells (1,726
cells), refits every arm on the remainder, and scores the masked cells. Rank
recovery is measured on the 620 models with at least 8 observed benchmarks.

## How the penalty is chosen (the point of the rerun)

The first version of this experiment used a single guessed `lambda = 2.0` for
both effects. That is not one shrinkage strength, because the two effects are
fitted from very different sample sizes — median **11** observations per model
versus median **270** per benchmark. A penalty of 2 shrinks a model effect by
2/13 of the way to zero and a benchmark effect by 2/272, so the guess was really
"strong shrinkage on models, none on benchmarks", not a tuned value.

The penalty is now chosen as follows:

1. The outer split (20% of cells) is the evaluation set and is never used to
   choose anything.
2. For each outer training split, an inner split masks 20% of *that* data,
   averaged over two reruns, and scores candidate penalty pairs.
3. A coordinate search over `lambda_model` in
   `{0, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32}` and `lambda_bench` in
   `{0, 0.1, 0.5, 1, 2, 4, 16, 64, 256, 1024}`, two sweeps, picks the pair.
4. Only then is the arm refitted on the full training split and scored on the
   untouched outer held-out cells.

A full penalty surface is also reported. It is a diagnostic on the outer split,
not a selection mechanism, and it exists only to show whether the penalty
matters at all.

## Results (mean over 5 seeds)

| Arm | MAE (z) | RMSE (z) | Spearman vs truth | top-10 overlap |
|---|---|---|---|---|
| `mean` | 0.8661 ± 0.0111 | 1.0220 | **0.9727** ± 0.0008 | 3.80 / 10 |
| `twoway2` (guessed λ=2) | 0.4731 ± 0.0104 | 0.5938 | 0.9445 ± 0.0016 | 6.80 / 10 |
| `twoway_tuned` | 0.4215 ± 0.0105 | 0.5416 | 0.8966 ± 0.0018 | 6.20 / 10 |
| `bt` | **0.4071** ± 0.0090 | **0.5219** | 0.8772 ± 0.0010 | **7.00 / 10** |

Penalties chosen by inner CV, per seed:

| Seed | `lambda_model` | `lambda_bench` | inner MAE |
|---|---|---|---|
| 0 | 0.0 | 0.0 | 0.4246 |
| 1 | 0.0 | 0.0 | 0.4238 |
| 2 | 0.1 | 0.0 | 0.4119 |
| 3 | 0.0 | 0.0 | 0.4271 |
| 4 | 0.0 | 0.0 | 0.4227 |

## The penalty surface

Outer held-out MAE, averaged over the 5 seeds (columns are `lambda_bench`):

| `lambda_model` \ `lambda_bench` | 0 | 0.1 | 0.5 | 1 | 2 | 4 | 16 | 64 | 256 | 1024 |
|---|---|---|---|---|---|---|---|---|---|---|
| **0.0** | **0.4214** | 0.4214 | 0.4215 | 0.4216 | 0.4219 | 0.4228 | 0.4299 | 0.4584 | 0.5093 | 0.5445 |
| 0.1 | 0.4217 | 0.4217 | 0.4218 | 0.4221 | 0.4225 | 0.4236 | 0.4316 | 0.4604 | 0.5101 | 0.5444 |
| 0.5 | 0.4278 | 0.4279 | 0.4282 | 0.4286 | 0.4294 | 0.4312 | 0.4412 | 0.4701 | 0.5152 | 0.5464 |
| 1.0 | 0.4404 | 0.4405 | 0.4409 | 0.4414 | 0.4424 | 0.4445 | 0.4556 | 0.4835 | 0.5238 | 0.5516 |
| 2.0 | 0.4710 | 0.4711 | 0.4716 | 0.4721 | 0.4732 | 0.4752 | 0.4857 | 0.5098 | 0.5422 | 0.5647 |
| 4.0 | 0.5284 | 0.5285 | 0.5289 | 0.5293 | 0.5300 | 0.5315 | 0.5390 | 0.5560 | 0.5783 | 0.5938 |
| 8.0 | 0.6071 | 0.6071 | 0.6073 | 0.6075 | 0.6079 | 0.6087 | 0.6128 | 0.6223 | 0.6348 | 0.6438 |
| 16.0 | 0.6906 | 0.6906 | 0.6907 | 0.6908 | 0.6909 | 0.6913 | 0.6929 | 0.6966 | 0.7020 | 0.7059 |
| 32.0 | 0.7589 | 0.7589 | 0.7590 | 0.7590 | 0.7590 | 0.7591 | 0.7595 | 0.7606 | 0.7622 | 0.7635 |

The surface is **monotone in both penalties**: every increment of shrinkage
makes cell prediction worse. The optimum is the corner `lambda = 0`, which means
plain two-way fixed effects with no penalty at all, and that is what inner CV
picked on 4 of 5 seeds. The guessed `2 | 2` point costs **0.473 vs 0.421**,
about 12% more MAE than the same model at its own best setting.

## What the numbers say

1. **Shrinkage does not help this matrix.** That is the main correction to the
   first run. Not "a smaller lambda is better" — the model's own best setting is
   no penalty: the curve rises gently up to `lambda ~ 1` and then steeply, and
   it never comes back down. For a matrix with 38% coverage, partial pooling toward the
   global mean is throwing away signal, not borrowing strength.
2. **Bradley-Terry is still the best cell-level imputer, but by much less than
   the untuned comparison suggested.** BT cuts MAE 53% versus the benchmark mean
   and **3.4%** versus the properly tuned two-way arm (0.4071 vs 0.4215). The
   first run reported 14% because the two-way arm was handicapped by its guessed
   penalty. BT wins on cells and RMSE, and its lead is modest.
3. **For ordering the whole table, do not impute at all.** Plain mean
   imputation recovers the true ranking best (0.9727). Every fitted imputer
   scores lower, and the *less* shrinkage the two-way arm uses, the worse its
   full-table ordering gets (0.9445 at λ=2 down to 0.8966 at λ=0) even as its
   cell accuracy improves. Penalising the model effect compresses outliers and
   that is exactly what a leaderboard ordering needs; it is also exactly what
   damages cell predictions.
4. **For the top of the board, imputation helps a lot.** Top-10 overlap goes
   from 3.8/10 (mean) to 7.0/10 (BT) and 6.8/10 (λ=2 two-way). A rankings page
   built on "average available" scores gets roughly six of its headline ten
   wrong compared with the full-data truth.
5. **The three goals want different estimators, and that tension is the
   actionable result.** Cell accuracy wants BT; full-table ordering wants
   observed-only mean; shortlist quality wants BT or a strongly shrunk two-way.

## Recommendation

- **Publish the table sorted by observed-only mean, with coverage shown per
  model.** No imputation for the master ordering — it is the most faithful
  ranker and it is honest about what is missing. Shipped in `build_site.py` as
  the `Evals measured` column on the all-models tab, counting the curated
  benchmarks above that a model has a non-zero score for.
- **Use Bradley-Terry strength to build "which models should I try"
  shortlists**, where it buys the best top-10 hit rate (7.0/10 vs 3.8/10 for the
  mean) at the best cell accuracy.
- **Do not ship ridge shrinkage as the default fill.** If a filled cell is
  needed for display, use the two-way model at `lambda = 0` (plain additive
  effects): it is the best setting its own inner CV finds, it is 3.4% behind BT
  on MAE, and it is easier to explain than a Bradley-Terry fit.
- **Never present an imputed cell as a measured score.** Label it derived.

## Limits of this experiment

- The penalty grid is coarse (10 x 10) and the selected point is its lower
  corner, so the data say "no penalty", not "exactly zero". A finer grid below
  1 would not change the direction of the result, only its precise value.
- The two-way penalties are selected on a single inner split per fold (averaged
  over two reruns) rather than full k-fold; with 1,726 held-out cells per outer
  seed the selection noise is small, but it is not zero.
- BT's ridge `lambda` was left at 1.0, so it was checked for sensitivity rather
  than tuned: on seeds 0 and 1, outer MAE moves only between 0.400 and 0.411
  across `lambda` in `{0.25, 1, 4, 16}` (≤1% of the metric). The BT numbers do
  not rest on that guess.
- BT is fitted on pairwise comparisons derived from continuous scores, so it
  assumes transitivity and discards magnitude; a true pairwise-preference corpus
  could rank differently.
- One dataset, one hold-out fraction (20%), 31 curated capability benchmarks.
  Prices, throughput and Elo columns are excluded as non-comparable scales.
- Only 620 of 734 models are rank-eligible (>= 8 observed benchmarks); the
  ranking conclusion says nothing about models below that threshold.

## Reproduce

    python3 experiments/imputation_eval.py --seeds 5 \
        --json experiments/results/imputation_eval.json

Runtime is about 3.5 minutes; the BT arm and the diagnostic surface dominate it.
