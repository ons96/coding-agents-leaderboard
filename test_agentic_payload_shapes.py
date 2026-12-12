"""parse_models must survive every payload shape AA has shipped.

The daily scrape crashed on 2026-12-12 with
AttributeError: 'str' object has no attribute 'get' at
src/agentic_scraper.py:93, because ``costPerTask`` is not always the flat dict
the parser assumes. Three shapes have been observed in the wild:

  nested  {"cost": {"total": 1.5, "input": 1.0, "output": 0.5, "reasoning": 0.0}}
  flat    {"total": 1.5, "input": 1.0, "output": 0.5, "reasoning": 0.0}
  scalar  "$1.50"  /  "1.50"  /  "n/a"

A scalar is still usable for the total column. A non-numeric scalar is not, and
must yield None rather than raising.
"""
import json

from src.agentic_scraper import parse_models


def _page(rows: list[dict]) -> str:
    payload = json.dumps({"initialModels": rows}).replace("\\", "\\\\").replace('"', '\\"')
    return f'<script>self.__next_f.push([1,"{payload}"])</script>'


def _row(**overrides) -> dict:
    row = {
        "id": "m1",
        "slug": "model-one",
        "name": "Model One",
        "creator": {"name": "Acme", "slug": "acme"},
        "intelligenceIndex": 42.0,
        "costPerTask": {"cost": {"total": 1.5, "input": 1.0, "output": 0.5, "reasoning": 0.25}},
        "outputTokensPerTask": {"cost": {"output": 300, "answer": 200, "reasoning": 100}},
        "evalCost": {"cost": {"total": 9.0}},
    }
    row.update(overrides)
    return row


def test_nested_cost_object():
    [m] = parse_models(_page([_row()]))
    assert m["cost_per_task_usd"] == 1.5
    assert m["cost_input_usd"] == 1.0
    assert m["cost_reasoning_usd"] == 0.25
    assert m["output_tokens"] == 300
    assert m["eval_cost_usd"] == 9.0


def test_flat_cost_object():
    [m] = parse_models(_page([_row(costPerTask={"total": 2.0, "input": 1.2, "output": 0.8})]))
    assert m["cost_per_task_usd"] == 2.0
    assert m["cost_input_usd"] == 1.2


def test_scalar_cost_string():
    [m] = parse_models(_page([_row(costPerTask="$1.50",
                                  outputTokensPerTask="300",
                                  evalCost="9")]))
    assert m["cost_per_task_usd"] == 1.5
    assert m["output_tokens"] == 300
    assert m["eval_cost_usd"] == 9.0


def test_unparseable_scalar_is_none_not_an_exception():
    [m] = parse_models(_page([_row(costPerTask="n/a", outputTokensPerTask=None)]))
    assert m["cost_per_task_usd"] is None
    assert m["output_tokens"] is None
    assert m["model"] == "Model One"
