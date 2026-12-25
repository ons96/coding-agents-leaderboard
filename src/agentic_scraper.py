"""Fetch + parse Artificial Analysis agentic *models* capability page.

The models/capabilities/agentic page (unlike the agents leaderboard) embeds a
top-level ``initialModels`` array in the RSC flight payload. Each entry is a
single model (not a harness+model combination) with capability metrics:
intelligence index, cost-per-task, time-per-task, output tokens, etc.

We reuse ``fetch_html`` from the agents scraper so retry/backoff logic stays in
one place.
"""

import json
import re
from typing import Optional

from .logger import setup_logger
from .scraper import fetch_html

logger = setup_logger()


def _extract_initial_models(html: str) -> list[dict]:
    """Pull the ``initialModels`` array from the RSC flight payload.

    This function specifically handles the key used in:
    https://artificialanalysis.ai/models/capabilities/agentic
    AND
    https://artificialanalysis.ai/evaluations/artificial-analysis-intelligence-index
    """
    pushes = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html)
    for block in pushes:
        decoded = block.encode().decode("unicode_escape")
        # Newer payloads keep the inner JSON escaped twice (\"initialModels\"),
        # so try both the raw decoded text and the unescaped text.
        for text in (decoded, decoded.replace('\\"', '"')):
            # Check for 'initialModels' or 'models' as the primary data array key
            for key in ["initialModels", "models"]:
                for m in re.finditer(f'"{key}"\\s*:\\s*\\[', text):
                    start = m.end() - 1
                    depth = 0
                    end = start
                    for i, ch in enumerate(text[start:], start):
                        if ch == "[":
                            depth += 1
                        elif ch == "]":
                            depth -= 1
                            if depth == 0:
                                end = i + 1
                                break
                    try:
                        arr = json.loads(text[start:end])
                    except json.JSONDecodeError:
                        continue
                    if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                        # Accept arrays of model dicts carrying at least a slug
                        # (or release.slug, as on /leaderboards/models).
                        first = arr[0]
                        if "slug" in first or isinstance(first.get("release"), dict):
                            return arr
    return []


def _number(value) -> Optional[float]:
    """Coerce a metric to float: 1.5, "1.5", "$1.50" -> 1.5; "n/a" -> None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace("$", "").replace(",", "").strip())
        except ValueError:
            return None
    return None


def _metric_parts(value) -> tuple:
    """Split a cost-like metric into (total, input, output, reasoning).

    AA has shipped three shapes for ``costPerTask`` and friends:
      nested  {"cost": {"total": 1.5, "input": 1.0, ...}}
      flat    {"total": 1.5, "input": 1.0, ...}
      scalar  "$1.50" or 1.5, which is the total and nothing else
    A scalar used to raise AttributeError and kill the whole daily scrape.
    """
    if isinstance(value, dict):
        inner = value.get("cost") if isinstance(value.get("cost"), dict) else value
        return (
            _number(inner.get("total")),
            _number(inner.get("input")),
            _number(inner.get("output")),
            _number(inner.get("reasoning")),
        )
    scalar = _number(value)
    return scalar, None, None, None


def _token_parts(value) -> tuple:
    """Split a token metric into (output, answer, reasoning), same shapes."""
    if isinstance(value, dict):
        inner = value.get("cost") if isinstance(value.get("cost"), dict) else value
        return (
            _number(inner.get("output")),
            _number(inner.get("answer")),
            _number(inner.get("reasoning")),
        )
    scalar = _number(value)
    return scalar, None, None


def _creator_field(value, field: str):
    """``creator`` is normally a dict, but tolerate a bare string."""
    if isinstance(value, dict):
        return value.get(field)
    if isinstance(value, str) and field == "name":
        return value
    return None


def parse_models(html: str) -> list[dict]:
    """Parse the raw HTML into a flat list of normalized model records.

    Handles both 'capabilities' pages (with cost/token metrics)
    and 'intelligence-index' / 'leaderboards' pages (which carry the index,
    measured index cost/time, prices, speed and per-benchmark scores directly).
    """
    raw = _extract_initial_models(html)
    if not raw:
        logger.error("No model rows found in page payload")
        return []

    models = []
    for row in raw:
        # Intelligence index might not have these nested objects.
        # We use .get() with empty dict fallback.
        cost_total, cost_input, cost_output, cost_reasoning = _metric_parts(row.get("costPerTask"))
        tok_output, tok_answer, tok_reasoning = _token_parts(row.get("outputTokensPerTask"))
        eval_total, _, _, _ = _metric_parts(row.get("evalCost"))
        release = row.get("release") if isinstance(row.get("release"), dict) else {}

        if cost_total is None:
            cost_total = _number(row.get("intelligenceIndexCostPerTask"))
        avg_time = _number(row.get("timePerTaskSeconds"))
        if avg_time is None:
            avg_time = _number(row.get("intelligenceIndexTimePerTask"))
        creator_name = _creator_field(row.get("creator"), "name") or row.get("modelCreatorName")
        creator_slug = _creator_field(row.get("creator"), "slug")
        scores = row.get("scores")

        models.append(
            {
                "id": row.get("id"),
                "slug": row.get("slug") or (release.get("slug") if release else None),
                "model": row.get("name"),
                "short_name": row.get("shortName"),
                "creator": creator_name,
                "creator_slug": creator_slug,
                "intelligence_index": row.get("intelligenceIndex"),
                "intelligence_index_is_estimated": row.get("intelligenceIndexIsEstimated"),
                "headline_value": row.get("headlineValue"),
                "is_reasoning": row.get("isReasoning"),
                "release_date": row.get("releaseDate"),
                "size_class": row.get("sizeClass") or row.get("paramClass"),
                "is_open_weights": row.get("isOpenWeights"),
                "deprecated": row.get("deprecated"),
                "cost_per_task_usd": cost_total,
                "cost_input_usd": cost_input,
                "cost_output_usd": cost_output,
                "cost_reasoning_usd": cost_reasoning,
                "output_tokens": tok_output,
                "answer_tokens": tok_answer,
                "reasoning_tokens": tok_reasoning,
                "eval_cost_usd": eval_total,
                "avg_execution_time_sec": avg_time,
                "input_price_per_1m": _number(row.get("price1mInputTokens")),
                "output_price_per_1m": _number(row.get("price1mOutputTokens")),
                "cache_hit_price_per_1m": _number(row.get("cacheHitPrice")),
                "output_speed_tps": _number(row.get("outputSpeed")),
                "scores": scores if isinstance(scores, dict) else None,
            }
        )

    logger.info(f"Parsed {len(models)} model rows from page payload")
    return models


