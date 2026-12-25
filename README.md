# Coding Agents Leaderboard Scraper

Automated scraper for the [Artificial Analysis Coding Agents](https://artificialanalysis.ai/agents/coding-agents) leaderboard.

## How it works

The page is a Next.js app that embeds the full leaderboard dataset in its React
Server Components (RSC) flight payload (`self.__next_f.push` chunks). The scraper
fetches the raw HTML and extracts the `benchmarkRows` array directly — **no browser
or JavaScript rendering required**. This is lighter and faster than a headless
Chromium approach and runs cleanly in CI and on low-memory machines.

## Outputs

Two independent datasets are scraped and exported:

- **Coding Agents** (`artificial_analysis_coding_agents.csv/.xlsx`) — harness+model
  rows from the [Coding Agents](https://artificialanalysis.ai/agents/coding-agents)
  page. One row per harness/model combination, scored per benchmark.
- **Agentic Models** (`artificial_analysis_agentic_models.csv/.xlsx`) — capability
  rows from the [Agentic](https://artificialanalysis.ai/models/capabilities/agentic)
  models page. One row per model with capability + cost/time breakdowns.

Shared outputs:
- `data/scrape_meta.json` / `data/site_data.json` (unified multi-tab payload)
- `docs/` — static GitHub Pages site: `index.html` (agents) + `models.html`
  (models), `search_apis.html` (Search API benchmark), cross-linked with a nav bar.

### Search APIs

The Search APIs tab extracts the 26 provider records from the embedded Next.js
RSC payload, with the semantic public leaderboard table as a validated fallback.
It rejects missing schemas, duplicate providers, or incomplete provider sets
before writing. A failed fetch retains the committed
last-known-good tab. Search/API costs are measured separately from model costs;
access labels and official pricing evidence are recorded in
`data/search_api_pricing.json`, with the checked date. Labels such as recurring
free quota, trial credits, and paid only are observations as of that date, not
claims that access is permanent.

The Search APIs table includes Search Index / Time (per s), calculated as the
Artificial Analysis Search Index divided by Time/Task in seconds. It is the
default descending sort so the most quality-efficient products appear first;
rows without a positive task time remain visible but have no derived value.

### Free hosted base models

The [Free Hosted Models dashboard](https://ons96.github.io/coding-agents-leaderboard/free_models.html) lists Intelligence Index rows whose base models have reviewed hosted zero-cost API routes. **Reasoning effort is assumed available, not verified:** the free provider may not support the exact high, medium, low, minimal, or non-reasoning configuration used in a leaderboard row. Different releases and specialized model variants are not treated as interchangeable. The default table shows every eligible scored row ordered by estimated Score/min; the row filter's **Pareto: fastest per Index** view keeps only rows no other eligible row beats on both estimated time and Index. Search and sort never recompute that global frontier.

### Which of *my* models are Pareto-optimal

The site's free filter is a curated list and goes stale. `free_frontier.py`
answers the narrower question: the frontier over models you can actually call.
It reads an opencode config (provider -> models), matches model IDs to
leaderboard rows (exact normalized slug first; ids missing a size or effort
token fall back to a looser match marked `~`), and prints the time/Index and
time/cost/Index frontiers with the route that serves each row. Rerun it
whenever providers change.

```bash
python free_frontier.py                               # ~/CodingProjects/opencode.json
python free_frontier.py --providers logfare,tokeness   # only the gateways you want
python free_frontier.py --min-index 30 --csv my_frontier.csv
```

A model with no AA Index or no time estimate cannot be ranked, so it never
appears; the script prints how many configured model IDs were unmatched. This
is availability from your config, not proof of free quota: narrow with
`--providers` to the gateways you use for zero-cost calls.

`data/verified_free_models.json` records leaderboard slugs, provider route IDs, evidence URLs, effort-assumption notes, and the review date. Add a row only after verifying free hosted input/output for the same base model; matching the leaderboard's effort is not required. Rows without an Index or score/min estimate are omitted. Unknown availability is not evidence of paid access; open weights alone do not qualify. Run `python build_site.py` to regenerate `docs/` after reviewing the inventory. The scheduled scrape also rebuilds the page from the committed inventory. Free quotas, prices, and availability can change between reviews.

Score/min uses estimated task duration from Artificial Analysis canonical token counts and output speed, **not measured task runtime or the free host's response speed**. See [Estimate calibration](#estimate-calibration) for the limitations.

## Pareto frontiers

Ranking by Score/min already divides by time, so comparing those scores again
double-counts quality and hides the real question: *what is the least model
that still clears the bar, and how long does it take?* Each leaderboard now
carries three Pareto flags and a row filter:

| Column | Objectives | Reads as |
|---|---|---|
| `Pareto (fast/Index)` (`pareto`) | min estimated time, max Index | fastest row at each quality level |
| `Pareto (fast+cheap+Index)` (`pareto_cost`) | min time, min cost, max Index | same, but a much cheaper row survives even when something slightly faster exists |
| `Pareto (cheap/Index)` (`pareto_cheap`) | min cost, max Index | cheapest row at each quality level, trained on budget rather than latency |

A row is kept only when no other row is at least as good on every objective
and strictly better on one. Objectives per tab: Coding Agents and Agentic
Models use Index, `avg_execution_time_sec`, and `cost_per_task_usd`;
Intelligence Index uses `est_time_per_task_min` and `est_cost_per_task_usd`;
Search APIs use Search Index, `time_per_task_seconds`, and combined search +
model cost. Rows missing any objective are never on a frontier and cannot
dominate anything, so incomplete source data cannot invent a winner.

The controls (`All rows` / `Complete data only` / `Pareto: fastest per Index` /
`Pareto: fastest + cheapest per Index` / `Pareto: cheapest per Index`) filter
rows without recomputing the frontier. Selecting a Pareto view sorts ascending
on its own axis: Time/Task for the fast views, cost per task for the cost/Index
view. The cost/Index frontier drops time from the comparison, so a slow, cheap
model at a given Index is not hidden by a fast, expensive one.
`Complete data only` drops rows lacking the tab's Index or its per-time ratio
(the Intelligence Index tab has 739 rows but only 126 Scored models and 115
with a Score/min value). The `Min Index` box hides rows below a capability bar,
which is the practical "this task needs at least X" cutoff: combine it with
`Pareto: fastest per Index` to get the fastest sufficient model.

Caveats: estimated time is derived from canonical token counts and output
speed, not measured task runtime (see [Estimate calibration](#estimate-calibration));
use the ordering, treat differences under a few percent as ties, and do not
compare absolute minutes across tabs. The cost axis is list price per task, not
a free-tier quota or model multiplier; quota-aware frontiers need that data
added to `data/verified_free_models.json` first.

## Cost, time and score together

Four live columns combine the two ratios (they appear on every tab that publishes
both cost and time, right after Score/$), plus one frozen rank:

| Column | Formula | Reads as |
|---|---|---|
| `Cost/min ($)` (`cost_per_min`) | cost per task / minutes per task | what a minute of the model running costs; a cheap-but-slow model shows up here |
| `Cost/hr ($)` (`cost_per_hour`) | cost per task / hours per task (= Cost/min x 60) | average API spend rate while a task runs, in dollars per hour; blank when cost or time is missing or time is 0 |
| `Cost+time/Task ($)` (`cost_plus_time`) | cost per task + minutes x `Time worth` / 60 | what a task really costs once waiting is priced in |
| `Score per $+time` (`score_per_all`) | Index / `Cost+time/Task` | the single number that weighs quality, money and time together |
| `Value rank (@ $15/hr)` (`value_rank`) | rank of `Score per $+time` at the default 15 $/hr, best first | the best-first ordering shipped with the table; click the header to sort |

`Cost/hr` is the same number as `Cost/min` times 60. It estimates API cost per
hour of agent work (cost per task divided by task time), not a full human hour
of output and not a wage. The time is measured execution time on Coding Agents
and Agentic Models, and estimated time on Intelligence Index (All), shown by
the time column on each tab.

`Cost/min` and `Cost/hr` need no assumption. The other two do, so the **Time worth** box in
the filters carries the rate and both columns recompute as you type. Enter an
amount in CAD or USD, per hour or per year, and the box shows the converted
USD/hr it is using. Annual amounts are divided by 2080 paid hours (40 h x
52 weeks); CAD amounts are divided by the editable CAD/USD field (default
1.40, check the current rate — it is not fetched live). Everything is saved
in the browser (`timeValue.v2`). The shipped default is 15 USD/hr, which is
what the frozen `Value rank` column uses; use the **Best value** sort button
to rank at your own rate instead.

Which rate? Not your wage by default — the value of an hour spent *waiting*
for the agent. If waiting blocks paid or client work, use that effective
rate. If the agent runs while you do other things, only the checking-in time
counts, so the rate is lower. For your own projects, use what you would pay
to buy back an hour. $15/hr is the sensible default until a job says
otherwise. Set the box to 0 and `Cost+time/Task` equals cost per task, so
`Score per $+time` falls back to Score/$. Raise it to price a slow model's
latency properly: at 15 $/hr a 40-minute task carries about $10 of waiting on
top of its token cost, which is usually the reason a cheap model stops
looking cheap (at 60 $/hr it would be about $40).

The `Pareto (fast+cheap+Index)` flag is the assumption-free version of the same
question: it keeps rows no other row beats on cost, time and Index at once.

### Weakest family (is it smart enough?)

The Index is an average, so a model can rank well and still be weak at one kind
of task. Two columns make that visible:

- `Weakest family %` — a number (sortable, and its own sort button): the lowest
  score among the families the model was actually run on.
- `Weakest family` — which family that is: `Terminal`, `SciCode`, `GPQA`, `HLE`.

So `12.0` + `Terminal` means "solves 12% of terminal-agentic tasks". Sort
Time/Task ascending and read the pair: fast, plus where it breaks.

Terminal uses `terminalBench40`, falling back to `terminalBench21` when the
40-task set was not run. Only real runs count: the source writes `0.0` for
"not run" on some columns (66 of the 72 zeros on `terminalBench40` belong to
models with a healthy `terminalBench21`), so a literal zero is treated as
missing and a model with no terminal eval simply has no Terminal score. Rows
with no measured family keep blank cells.

## Columns

All tabs also expose the `Pareto (fast/Index)` / `Pareto (fast+cheap+Index)` /
`Pareto (cheap/Index)` flags, the Free API markers (Coding Agents, Agentic
Models, Intelligence Index), and the row filter described above. Each table
pins its model (or provider) column to the left edge and its header row to the
top of the table pane, which is the only scroller on the page. Scrolling down
carries the page header and the filter bar away and then stops at the column
headers; sideways they stay pinned, so panning across a wide row never carries
the controls off the screen (`.topbar` is `position:sticky;left:0`). The pager
sits under the table and is always visible. Keeping the table inside the
scroller also stops a wide table from widening the page itself, which on phone
browsers triggers a zoomed-out viewport where sticky positioning stops working.

On a phone the frozen column is capped at 40% of the viewport and the model's
variant (`Claude Sonnet 5.5` / `xhigh`) drops to a second, smaller line, so the
name stays readable in a narrow strip. The measured columns then come straight
after it; the remaining identity columns (slug, creator, release date, flags)
move to the end. Desktop order is unchanged.

**Coding Agents** — Harness, Model, Creator, Provider, Index Score, DeepSWE,
Terminal-Bench v2.1, SWE-Atlas-QnA, Cost per Task, Avg Execution Time, Token
Usage, plus derived value metrics (Score/$, Score/min, $/Score, Tokens/s) and
the cost/time combinations (Cost/min, Cost/hr, Cost+time/Task, Score per $+time).

**Agentic Models** — Model, Short Name, Creator, Agentic Index, Headline Value,
Reasoning flag, Release Date, Size Class, Open Weights flag, Cost per Task /
input / output / reasoning, Output/Answer/Reasoning tokens, Eval Cost, Avg
Execution Time, plus derived value metrics (Score/$, Score/min, $/Score,
Output Tok/s, Score/1k Output Tokens).

### Model vs Agent leaderboard metrics

The two tabs answer different questions:

| Metric | Coding Agents tab | Agentic Models tab |
|---|---|---|
| Granularity | harness × model combos | per-model capabilities |
| Core score | Index Score (benchmark avg) | Agentic Index (capability) |
| Benchmarks | DeepSWE, Terminal-Bench v2.1, SWE-Atlas-QnA | headline value, reasoning, open weights |
| Cost model | cost per task per combo | input/output/reasoning cost split |
| Token usage | total/input/output tokens | output/answer/reasoning token split |

Both export the same derived value ratios (Score/$, Score/min, $/Score) so the
cost-effectiveness framing is consistent across tabs; only the underlying score
and cost fields differ.

## Run locally

```bash
pip install -r requirements.txt
python main.py
python build_site.py   # optional: regenerate docs/ site
```

## Schedule

Daily `cron: '0 6 * * *'` runs `check_aa_change.py --mode check`, which hashes
only the embedded dataset payload of the 3 AA source pages (ignores HTML-shell
churn like build IDs). The full scrape + Pages deploy runs only when the hash
differs from `data/aa_source_hashes.json` — so new-model releases land on the
site within ~24h instead of waiting for Sunday. Weekly Sunday cron + manual
`workflow_dispatch` (with `force_full` to bypass the gate) remain as backstop.
On change it commits via `github-actions[bot]` (data + new baseline hashes)
and deploys `docs/` to GitHub Pages.

## Estimate calibration

`est_cost_per_task_usd` / `est_time_per_task_min` in
`data/artificial_analysis_intelligence_index_full.csv` are ESTIMATES from
public suite token totals x list pricing, not AA-measured values (AA ships no
measured per-task cost/time for these models). Calibrated 2026-09-06 against
measured coding-agents values (`python calibrate_estimates.py`, n=40 matched
models): cost measured/est median 34.4x (IQR 23.5-55.6), time 13.0x (IQR
7.7-18.9), cost-rank Spearman 0.80. Rule of thumb: multiply est cost by ~30
for agentic-task spend; ranking models by est cost is reliable. Rerun
`calibrate_estimates.py` after any fresh scrape (new models, price or suite
changes) to confirm the factors still hold.

## Historical archive

The daily job also keeps a growing history of AA model data. The archive is a
SQLite database at `data/archive/aa_archive.db` (not committed; rebuilt on
every run), raw payloads under `data/archive/raw/`, and exports under
`data/archive/exports/` (CSV + JSON, committed). See
[`docs/specs/historical-archive.md`](docs/specs/historical-archive.md) for the
provenance classes, reconstruction method and limitations.

```bash
python history_archive.py ingest-current   # snapshot the 4 CSVs in data/
python history_archive.py import-git       # backfill from git history of data/*.csv
python history_archive.py import-raw       # re-ingest stored raw payloads (no network)
python history_archive.py import-wayback --from 2026-04 --to 2026-12 --sleep 3
python history_archive.py recover          # fill gaps: history -> reconstruct -> unavailable
python history_archive.py export           # write CSV + JSON exports
python history_archive.py status           # counts by dataset, provenance, missing
AA_API_KEY=... python aa_api_collect.py    # official Data API v2 (optional)
```

Exports:

| File | Contents |
|---|---|
| `aa_models.csv` / `.json` | one row per model, current and retired, latest values with provenance and missing fields, plus newest measured cost/time ever seen and newest index score from any version (with date and version; index versions are not comparable) |
| `aa_measurements_history.csv` / `.json.gz` | every stored observation with timestamp, source, provenance, methodology |
| `aa_benchmark_scores.csv` / `.json.gz` | per-benchmark scores with `comparable_group` |
| `aa_benchmark_versions.csv` / `.json` | benchmark versions and comparability notes |
| `aa_missing_data.json` | missing cost/time per model with recovery status and reason |
