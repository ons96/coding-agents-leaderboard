"""Tests for filling agentic-model time/cost columns from the index extract."""

import json
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.main import _backfill_models_from_index


def _write_index(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir(exist_ok=True)
    idx = pd.DataFrame([
        {
            "slug": "model-a",
            "name": "Model A",
            "intelligenceIndex": 50.0,
            "intelligenceIndexTimePerTask": 120.0,
            "est_time_per_task_min": 2.0,
            "est_cost_per_task_usd": 1.5,
            "est_output_tokens_per_task": 1000.0,
            "est_answer_tokens_per_task": 600.0,
            "est_reasoning_tokens_per_task": 400.0,
            "outputSpeed": 200.0,
        },
        {
            "slug": "model-b-max",
            "name": "Model B",
            "intelligenceIndex": 60.0,
            "intelligenceIndexTimePerTask": None,
            "est_time_per_task_min": None,
            "est_cost_per_task_usd": 2.0,
            "est_output_tokens_per_task": 2000.0,
            "est_answer_tokens_per_task": 1200.0,
            "est_reasoning_tokens_per_task": 800.0,
            "outputSpeed": 50.0,
        },
    ])
    idx.to_csv(tmp_path / "data" / "artificial_analysis_intelligence_index_full.csv", index=False)


def test_time_filled_even_when_cost_is_measured(tmp_path, monkeypatch):
    _write_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    df = pd.DataFrame([
        {
            "slug": "model-a",
            "model": "Model A",
            "cost_per_task_usd": 3.0,
            "avg_execution_time_sec": None,
            "intelligence_index": None,
            "output_tokens": None,
        },
    ])
    out = _backfill_models_from_index(df)
    assert out.loc[0, "cost_per_task_usd"] == 3.0  # measured cost wins
    assert out.loc[0, "avg_execution_time_sec"] == 120.0  # measured AA time
    assert out.loc[0, "output_tokens"] == 1000.0


def test_name_match_and_time_reconstruction(tmp_path, monkeypatch):
    _write_index(tmp_path)
    monkeypatch.chdir(tmp_path)
    df = pd.DataFrame([
        {
            "slug": "model-b-short",
            "model": "Model B",
            "cost_per_task_usd": 2.5,
            "avg_execution_time_sec": None,
            "intelligence_index": None,
            "output_tokens": 5000.0,
        },
    ])
    out = _backfill_models_from_index(df)
    # Matched by display name; time reconstructed from output tokens / speed.
    assert out.loc[0, "cost_per_task_usd"] == 2.5
    assert out.loc[0, "avg_execution_time_sec"] == 100.0
    assert out.loc[0, "intelligence_index"] == 60.0
