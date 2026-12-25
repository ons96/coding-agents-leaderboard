# Historical Artificial Analysis archive

The archive stores Artificial Analysis (AA) model measurements over time:
Intelligence Index scores, cost per task, time per task, token counts,
prices, output speed, benchmark scores and benchmark versions. It keeps
models that disappear from the current AA catalogue and never overwrites a
historical measurement.

## Where the data lives

| Path | Committed? | Role |
|---|---|---|
| `data/archive/aa_archive.db` | no (rebuilt) | SQLite archive: snapshots, models, observations, benchmark_scores, missing_data |
| `data/archive/raw/` | yes | gzip raw payloads (website CSVs, API JSON, Wayback HTML) + `manifest.jsonl` |
| `data/archive/exports/` | yes | unified CSV + JSON exports |
| `data/*.csv` | yes | existing live scraper outputs (unchanged) |

The SQLite file is rebuilt by the workflow from (1) the CSV files in git
history (`import-git`), (2) the raw payloads in `data/archive/raw/`
(`import-raw`), and (3) the current `data/*.csv` (`ingest-current`). This keeps
the repository small and makes the archive reproducible.

## Collection sources

1. **Official AA Data API v2** (`aa_api_collect.py`, `src/aa_api.py`):
   `/api/v2/language/models` (Pro) with fallback to `/language/models/free`,
   `/api/v2/language/agents/coding`, `/api/v2/language/decision`. Needs the
   repository secret `AA_API_KEY`. Without it the script skips with a message
   and exit code 0. Raw JSON is stored and provenance is `official_aa_api`.
   The free endpoint returns 401 without a key; Pro-only endpoints return 403
   on a free key and are recorded as unavailable.
2. **Public AA website** (`main.py`, `src/scraper.py`, `src/agentic_scraper.py`):
   the existing daily scrape. Parsers now also read `slug`, `deprecated`,
   per-benchmark `scores`, input/output/cache prices and output speed from the
   embedded page payload.
3. **Git history of `data/*.csv`** (`import-git`): every past committed version
   of the four AA CSVs is a snapshot, with `raw_ref = git:<sha>:<path>`.
4. **Wayback Machine** (`import-wayback`): snapshots of
   `artificialanalysis.ai/agents/coding-agents` (`parse_agents`) and
   `artificialanalysis.ai/leaderboards/models` (`parse_models`, payload contains
   `initialModels`). Raw HTML is stored gzipped under `raw/wayback/`. Run this
   manually; it is not scheduled because the Wayback API rate-limits.

## Provenance

Every observation row has a `provenance` field and per-metric type fields
(`intelligence_type`, `cost_type`, `time_type`).

| Value | Meaning |
|---|---|
| `official_aa_api` | value from the official AA Data API |
| `official_aa_website` | value from the live public AA website payload |
| `historical_aa_archive` | value recovered from an earlier snapshot (git or Wayback) |
| `reconstructed` | computed from token counts x list prices or tokens / speed |
| `estimated` | pre-computed estimate shipped in AA's intel-index CSV |
| `independent` | reserved for legitimate independent public datasets (none ingested) |

`measured`, `reconstructed` and `estimated` are never mixed without a label.
A row can contain a measured index and an estimated cost/time (the intel-index
CSV does this); in that case `provenance` stays the source and `cost_type` /
`time_type` say `reconstructed` or `estimated`, with `methodology` JSON
attached. `aa_models.csv` adds `cost_type`, `time_type`, `has_measured_cost`,
`has_measured_time`, `has_reconstructed_cost`, `cost_source` and
`missing_fields` so estimates are never mistaken for AA measurements.

Columns that look back across all snapshots and versions:

- `latest_measured_cost_usd` / `latest_measured_time_sec`, with `_at` (date)
  and `_version` (index or benchmark version): the newest measured value ever
  stored for the model, even if it comes from an older AA version where the
  model still appeared. It is `measured` only, never reconstructed or
  estimated.
- `latest_index_score_any_version`, with `latest_index_score_version` and
  `latest_index_score_at`: the newest recorded Intelligence Index score from
  any index version. The score may be lower than an older-version score because
  AA re-baselines the index, so compare scores only within one version.

These columns never replace the current-version columns (`intelligence_score`,
`cost_per_task_usd`, `time_per_task_sec`). They are convenience views only.

## Model and benchmark identity

- `model_id` is the AA slug (or a slugified display name when no slug exists).
  It stays stable when the model disappears.
- `model_version` and `variant` come from `parse_model_identity` (version
  number and reasoning-effort/mode tokens). They are aids only; the full slug
  remains the id so variants are never merged.
- `benchmark` is the AA benchmark key, `benchmark_version` is parsed from it
  (`terminalbench-4-1` -> family `terminalbench`, version `4.1`). The
  Intelligence Index / coding-agent index version is stored in `index_version`.
- `benchmark_scores` is unique per snapshot, model, dataset, benchmark and
  benchmark_version: a new benchmark version adds rows, it never overwrites old
  ones. Export rows carry `comparable_group = family@version`; the version
  table states when versions are not directly comparable.

## Duplicate prevention

- Snapshots are unique on `(dataset, content_sha256)`. The same payload seen
  through another source (for example yesterday's CSV replayed from git
  history) is the same snapshot and is skipped.
- Observations are skipped when all values equal the latest earlier row for the
  same model / dataset / benchmark / harness / provider. Unchanged values are
  not repeated on every snapshot; the snapshot itself keeps the timestamp and
  payload. A changed value (score, price, cost, time, speed) inserts exactly one
  new row.
- Benchmark scores are skipped when the score equals the previous row for the
  same model / dataset / benchmark / benchmark_version.

## Missing-data recovery

`history_archive.py recover` checks every model in the latest catalogue for
measured cost per task and time per task, in this order:

1. local archive history: a measured value in an earlier snapshot ->
   `recovered` (with the snapshot and date);
2. token/price/speed inputs in the latest observation -> a new row with
   provenance `reconstructed`, `cost_type`/`time_type = reconstructed`,
   confidence `low` and full methodology;
3. otherwise `unavailable` with the list of missing inputs.

Results are stored in `missing_data` and exported as `aa_missing_data.json`.
Unrecoverable fields stay marked `unavailable`; nothing is invented.

## Reconstruction method (`src/reconstruct.py`, estimator `reconstruct-1`)

- Cost per task: `uncached_input/1e6 * input_price + cached_input/1e6 *
  cache_hit_price (or input_price) + billed_output/1e6 * output_price`.
  `billed_output` includes reasoning tokens (AA counts reasoning in output).
- Time per task: `billed_output / output_tokens_per_second + overhead`.
- Assumptions recorded in each methodology: list prices (no discounts),
  reasoning billed at output price, decode time only (no prefill, TTFT, tool
  calls, retries), and an unknown benchmark workload mix. One task is not the
  AA weighted index average.
- Intel-index estimate fields (`est_cost_per_task_usd`,
  `est_time_per_task_min`) are labelled `reconstructed` when the row has
  `canonicalEvalTokenCounts`, else `estimated`. The calibration limits are in
  the README (about 30x cost and 13x time vs measured coding-agent tasks).

## Limitations and unavailable data

- No `AA_API_KEY` was available, so the official API collector is tested only
  with mock payloads. Set the repository secret `AA_API_KEY` to enable it.
- Pro/Commercial-only fields and endpoints cannot be read without a paid key.
- Records before 2026-04 (Wayback) / 2026-08 (git history) are not available
  from these sources.
- The Intelligence Index version of older website snapshots is not shown on the
  page; such scores are stored with an empty `index_version`.
- Planned or announcement-only models are not part of the measured catalogue.
- Wayback Machine rate-limits (429 / redirects / connection errors). Failures
  are reported per snapshot and do not stop the import.
- Legacy `estimated` cost/time values cannot be recomputed because their inputs
  were never published; they are kept labelled `estimated`.
- The standalone aggregate repository `ons96/llm-leaderboard-aggregate` is
  private and was not modified.

## Tests

`test_history_archive.py` covers API payload parsing, website extraction,
snapshot preservation, model and benchmark version identity, cost and time
reconstruction, missing-data handling, provenance, duplicate prevention,
exports, failure handling and raw-payload recovery. Run `pytest` from the
repository root.
