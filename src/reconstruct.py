"""Transparent per-task cost/time reconstruction.

Artificial Analysis publishes measured cost-per-task and time-per-task for some
leaderboards (coding agents, decision index) and for some models. For the rest
it publishes only token counts, prices and speed. These helpers turn those
inputs into clearly-labelled *reconstructed* values.

Rules (see docs/specs/historical-archive.md):
* Reconstruct only when every required input is present and positive.
* Never label a reconstruction as an official AA measurement.
* Return the formula, inputs, assumptions and missing inputs with every value
  so the archive can store the methodology next to the number.
"""

from __future__ import annotations

ESTIMATOR_VERSION = "reconstruct-1"


def _positive(value) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f <= 0:  # NaN or non-positive
        return None
    return f


def _non_negative(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f < 0:
        return None
    return f


def reconstruct_cost_per_task(
    *,
    input_tokens,
    output_tokens,
    input_price_per_1m,
    output_price_per_1m,
    reasoning_tokens=None,
    cached_input_tokens=None,
    cache_hit_price_per_1m=None,
    output_includes_reasoning: bool = True,
) -> dict:
    """Cost per task in USD from token counts and list prices.

    cost = (uncached_input / 1e6 * input_price)
         + (cached_input / 1e6 * cache_hit_price or input_price)
         + (billed_output / 1e6 * output_price)

    ``billed_output`` is ``output_tokens`` when reasoning is already included in
    it (AA coding-agent rows count reasoning in output tokens), otherwise
    ``output_tokens + reasoning_tokens``.
    """
    missing: list[str] = []
    inp = _non_negative(input_tokens)
    out = _non_negative(output_tokens)
    p_in = _non_negative(input_price_per_1m)
    p_out = _non_negative(output_price_per_1m)
    if inp is None:
        missing.append("input_tokens")
    if out is None:
        missing.append("output_tokens")
    if p_in is None:
        missing.append("input_price_per_1m")
    if p_out is None:
        missing.append("output_price_per_1m")
    if missing:
        return {"value": None, "methodology": _methodology(missing=missing)}

    cached = _non_negative(cached_input_tokens) or 0.0
    cached = min(cached, inp)
    uncached = max(inp - cached, 0.0)
    p_cache = _non_negative(cache_hit_price_per_1m)
    cache_priced = cached > 0 and p_cache is not None
    billable_out = out if output_includes_reasoning else out + (_non_negative(reasoning_tokens) or 0.0)

    value = (
        uncached / 1_000_000 * p_in
        + (cached / 1_000_000 * (p_cache if cache_priced else p_in))
        + billable_out / 1_000_000 * p_out
    )
    assumptions = [
        "list prices apply (no negotiated discounts)",
        "reasoning tokens are billed at the output price",
        "reasoning tokens are part of output_tokens"
        if output_includes_reasoning
        else "reasoning tokens are billed separately from output_tokens",
        "benchmark workload mix and weighting are unknown; this is one task, not the AA weighted index average",
        "retries, failed runs and infrastructure variance are excluded",
    ]
    if cached > 0 and not cache_priced:
        assumptions.append("cached input priced at the input price (no cache-hit price available)")
    return {
        "value": round(value, 6),
        "methodology": _methodology(
            missing=[],
            inputs={
                "input_tokens": inp,
                "cached_input_tokens": cached if cached else None,
                "output_tokens": out,
                "reasoning_tokens": _non_negative(reasoning_tokens),
                "input_price_per_1m": p_in,
                "output_price_per_1m": p_out,
                "cache_hit_price_per_1m": p_cache,
            },
            assumptions=assumptions,
        ),
    }


def reconstruct_time_per_task(
    *,
    output_tokens,
    output_tokens_per_second,
    reasoning_tokens=None,
    output_includes_reasoning: bool = True,
    overhead_sec=0.0,
) -> dict:
    """Time per task in seconds from output tokens and output speed.

    time = billable_output_tokens / output_tokens_per_second + overhead_sec
    """
    missing: list[str] = []
    out = _non_negative(output_tokens)
    speed = _positive(output_tokens_per_second)
    if out is None:
        missing.append("output_tokens")
    if speed is None:
        missing.append("output_tokens_per_second")
    if missing:
        return {"value": None, "methodology": _methodology(missing=missing)}

    overhead = _non_negative(overhead_sec) or 0.0
    billable_out = out if output_includes_reasoning else out + (_non_negative(reasoning_tokens) or 0.0)
    value = billable_out / speed + overhead
    assumptions = [
        "decode time only: output tokens divided by steady-state output speed",
        "prefill, time to first token, tool calls, retries and infra variance are excluded",
        "benchmark workload mix and weighting are unknown; this is one task, not the AA weighted index average",
    ]
    return {
        "value": round(value, 3),
        "methodology": _methodology(
            missing=[],
            inputs={
                "output_tokens": out,
                "reasoning_tokens": _non_negative(reasoning_tokens),
                "output_tokens_per_second": speed,
                "overhead_sec": overhead,
            },
            assumptions=assumptions,
        ),
    }


def missing_inputs_for(metric: str, observation: dict) -> list[str]:
    """List inputs that block reconstruction for ``metric`` on an observation."""
    if metric == "cost_per_task_usd":
        needed = ("input_tokens", "output_tokens", "input_price_per_1m", "output_price_per_1m")
        return [k for k in needed if observation.get(k) is None]
    if metric == "time_per_task_sec":
        needed = ("output_tokens", "output_speed_tps")
        return [k for k in needed if observation.get(k) is None]
    return ["unknown_metric"]


def _methodology(*, missing, inputs=None, assumptions=None) -> dict:
    return {
        "estimator": ESTIMATOR_VERSION,
        "kind": "reconstructed",
        "official_aa_measurement": False,
        "inputs": inputs or {},
        "missing": missing,
        "assumptions": assumptions or [],
        "confidence": "low",
    }
