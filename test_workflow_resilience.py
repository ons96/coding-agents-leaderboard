"""One optional upstream must not take the whole daily build down.

Board #1490: the daily scrape failed three days running because the
intelligence-index extractor could no longer find its manifest on
artificialanalysis.ai. That step is one optional data source; the site, the
coding-agents tables and the Pages deploy do not need it. When it fails the job
must keep the last good CSV and continue, instead of stopping before main.py.
"""
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent / ".github" / "workflows" / "scrape.yml"
EXTRACTOR = "intel_index_full_extract.py"


def _steps() -> list[dict]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    jobs = data.get("jobs") or {}
    scrape = jobs.get("scrape") or {}
    return scrape.get("steps") or []


def test_extractor_step_is_non_fatal():
    step = next(s for s in _steps() if EXTRACTOR in str(s.get("run", "")))
    assert step.get("continue-on-error") is True, (
        "the intelligence-index extractor must be continue-on-error: its upstream "
        "can disappear without the rest of the leaderboard being stale"
    )


def test_extractor_failure_is_annotated():
    """A silent skip would hide the data going stale; the run must say so."""
    j = " ".join(str(s.get("run", "")) for s in _steps())
    assert "::warning" in j and "intel" in j.lower()
