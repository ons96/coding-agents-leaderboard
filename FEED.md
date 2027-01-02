# Shared Artificial Analysis feed

This repository is the single Artificial Analysis (AA) scraper and feed for the
`ons96` projects. Other repositories must read these committed outputs instead
of scraping AA again or calling the official AA API:

| Feed file | Contents |
|---|---|
| `data/artificial_analysis_intelligence_index_full.csv` | AA Intelligence Index, output speed, latency, prices, context, estimated cost/time per task |
| `data/artificial_analysis_agentic_models.csv` | Agentic capability, cost and time rows |
| `data/artificial_analysis_coding_agents.csv` | Coding-agent harness + model rows |
| `data/archive/exports/aa_models.csv` | Archived AA model snapshots |

Raw URLs: `https://raw.githubusercontent.com/ons96/coding-agents-leaderboard/main/<file>`.

Keep the scraper. The official AA API does not provide every field consumers
use. The scrape schedule is unchanged (daily change check at 06:00 UTC plus the
weekly Sunday run).

Consumers:

- `ons96/stealth-llm-intelligence-hub` (`sleuth/frontier.py`)
- `ons96/llm-leaderboard-aggregate` (`modeldb_builder/sources/aa_feed.py`)
