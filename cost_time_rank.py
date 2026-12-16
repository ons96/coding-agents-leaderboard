#!/usr/bin/env python3
"""Rank models by combined cost + time per task (offline twin of the site
columns in build_site.add_combo_columns / site_template.html comboVal).

The site already publishes, per row:
  cost_per_min   = cost_per_task / minutes_per_task
  cost_plus_time = cost_per_task + minutes * time_worth_per_hour / 60
  score_per_all  = score / cost_plus_time
with cost/time/score taken from AA's per-task estimates. This script applies
exactly those formulas offline, so the ranking runs without the website:
quality is a hard gate (--min-index), then every scored row is ranked by
cost_plus_time ascending (lower is better), with the three Pareto flags
(fast/Index, fast+cheap+Index, cheap/Index) attached for the
assumption-free view.

Two input shapes are supported:
  --source coding-agents : data/artificial_analysis_coding_agents.csv
                           (harness x model rows; MEASURED cost + execution
                           time; score = index_score 0..1)
  --source intelligence    : data/artificial_analysis_intelligence_index_full.csv
                           (per-model rows; ESTIMATED cost/time from canonical
                           token counts, see README "Estimate calibration";
                           score = intelligenceIndex 0..~65)

Use --free-providers to price rows whose AA cost is list price but whose
route you hold for free (your own opencode providers): their cost becomes 0
and the $ term drops out, leaving only waiting time. The names come from
your config file (any config.json with a top-level "provider" object;
opencode.stock.json works). Restrict the intersection with
--only-providers logfare,tokeness, and --include-fuzzy to also match loose
slug keys (marked "~", same rule as free_frontier.py).

Examples:
  python cost_time_rank.py --min-index 45 --top 20
  python cost_time_rank.py --source intelligence --min-index 35 --time-worth 30
  python cost_time_rank.py --config ~/.config/opencode/opencode.stock.json \
      --free-providers --only-providers logfare,tokeness --min-index 30

Cost 0 is never divided by: at a time-worth of 0 a free row has
cost_plus_time == 0 and score_per_all is undefined (printed as "-"); it
still ranks first on cost_plus_time, which is the honest answer.
"""

import argparse
import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CODING_CSV = ROOT / "data" / "artificial_analysis_coding_agents.csv"
INTEL_CSV = ROOT / "data" / "artificial_analysis_intelligence_index_full.csv"

# Default worth of an hour waiting, USD. Matches build_site.DEFAULT_TIME_WORTH
# and the site's Time worth box; override with --time-worth.
DEFAULT_TIME_WORTH = 15.0

# Reuse free_frontier's slug matching so "callable" means the same here as
# on the site frontier tool. Import is same-directory stdlib-free of deps.
sys.path.insert(0, str(ROOT))
from free_frontier import fuzzy_slug, load_config, norm_slug  # noqa: E402


def num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def cost_per_min(cost, minutes):
    """Dollars per minute of runtime; None when either side is missing."""
    if cost is None or minutes is None or minutes <= 0:
        return None
    return cost / minutes


def cost_plus_time(cost, minutes, time_worth_per_hour):
    """What a task really costs once waiting is priced in (site formula)."""
    if cost is None or minutes is None:
        return None
    return cost + minutes * time_worth_per_hour / 60.0


def score_per_all(score, blended):
    """Score per blended dollar; None for missing/non-positive blended."""
    if score is None or blended is None or blended <= 0:
        return None
    return score / blended


def load_coding_agents(path: Path) -> list:
    rows = []
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            score = num(row.get("index_score"))
            cost = num(row.get("cost_per_task_usd"))
            seconds = num(row.get("avg_execution_time_sec"))
            if score is None or seconds is None:
                continue
            rows.append({
                "name": f"{row.get('model', '')} [{row.get('harness', '')}]",
                "slug": "",
                "match_key": norm_slug(row.get("model", "")),
                "score": score,
                "cost": cost,
                "minutes": seconds / 60.0,
                "source": "measured",
            })
    return rows


def load_intelligence(path: Path) -> list:
    rows = []
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            score = num(row.get("intelligenceIndex"))
            minutes = num(row.get("est_time_per_task_min"))
            if score is None or minutes is None:
                continue
            rows.append({
                "name": row.get("shortName") or row.get("name") or "",
                "slug": row.get("slug") or "",
                "match_key": norm_slug(row.get("slug") or ""),
                "score": score,
                "cost": num(row.get("est_cost_per_task_usd")),
                "minutes": minutes,
                "source": "estimated",
            })
    return rows


def pareto_flags(rows: list) -> dict:
    """slug/name -> (fast/Index, fast+cheap+Index, cheap/Index) keep flags.

    Minimise time and cost, maximise score. Rows missing cost never enter
    the cost frontiers (same rule as build_site._frontier_flags).
    """
    def dominates(a, b, objs):
        return (all(x <= y for x, y in zip(objs(a), objs(b)))
                and any(x < y for x, y in zip(objs(a), objs(b))))

    def frontier(objs, needs_cost):
        pts = [r for r in rows if r["cost"] is not None or not needs_cost]
        keep = set()
        for r in pts:
            if not any(dominates(o, r, objs) for o in pts if o is not r):
                keep.add(r["name"])
        return keep

    fast = frontier(lambda r: (r["minutes"], -r["score"]), False)
    full = frontier(lambda r: (r["minutes"], r["cost"], -r["score"]), True)
    cheap = frontier(lambda r: (r["cost"] if r["cost"] is not None else 0.0,
                                 -r["score"]), True)
    return {r["name"]: (r["name"] in fast, r["name"] in full, r["name"] in cheap)
            for r in rows}


def apply_config(rows: list, config_path: Path, only_providers: set,
                 include_fuzzy: bool, price_free: bool) -> tuple[list, set]:
    """Intersect rows with config routes; optionally price matched rows at 0.

    Exact normalized-slug match first; fuzzy (marked "~" on the route)
    only when include_fuzzy. Returns (kept rows, unmatched ids).
    """
    config = load_config(config_path)
    if only_providers:
        config = {k: v for k, v in config.items() if k in only_providers}
        if not config:
            raise SystemExit(f"no matching providers in config: {sorted(only_providers)}")
    by_key = {}
    for r in rows:
        by_key.setdefault(r["match_key"], []).append(r)
    by_fuzzy = {}
    for key in by_key:
        by_fuzzy.setdefault(fuzzy_slug(key), []).append(key)

    kept, seen_names, unmatched = [], set(), set()
    for provider, model_ids in config.items():
        for model_id in model_ids:
            key = norm_slug(model_id)
            targets = by_key.get(key)
            via_fuzzy = False
            if not targets and include_fuzzy:
                loose = by_fuzzy.get(fuzzy_slug(model_id))
                if loose:
                    targets = [r for k in loose for r in by_key[k]]
                    via_fuzzy = True
            if not targets:
                unmatched.add(model_id)
                continue
            for target in targets:
                if target["name"] in seen_names:
                    continue
                seen_names.add(target["name"])
                priced = dict(target)
                if price_free:
                    priced["cost"] = 0.0
                priced["route"] = f"{provider}/{model_id}" + ("~" if via_fuzzy else "")
                kept.append(priced)
    return kept, unmatched


def ranked(rows: list, time_worth: float, min_index: float) -> list:
    out = []
    for r in rows:
        if r["score"] < min_index:
            continue
        blended = cost_plus_time(r["cost"], r["minutes"], time_worth)
        out.append({**r,
                    "cost_per_min": cost_per_min(r["cost"], r["minutes"]),
                    "cost_plus_time": blended,
                    "score_per_all": score_per_all(r["score"], blended)})
    out.sort(key=lambda r: (r["cost_plus_time"] is None,
                            r["cost_plus_time"] if r["cost_plus_time"] is not None else 0.0,
                            -r["score"]))
    return out


def fmt(value, spec):
    return "-" if value is None else format(value, spec)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source", choices=("coding-agents", "intelligence"),
                    default="coding-agents")
    ap.add_argument("--csv", type=Path, default=None,
                    help="input CSV (default: the repo's own for --source)")
    ap.add_argument("--min-index", type=float, default=0.0,
                    help="quality gate: drop rows below this score")
    ap.add_argument("--time-worth", type=float, default=DEFAULT_TIME_WORTH,
                    help="dollars per hour your waiting time is worth (site default 15)")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--config", type=Path, default=None,
                    help="opencode-style config JSON with a top-level provider object")
    ap.add_argument("--free-providers", action="store_true",
                    help="with --config: price matched rows at $0 (routes you hold free)")
    ap.add_argument("--only-providers", default="",
                    help="comma-separated provider names to keep from --config")
    ap.add_argument("--include-fuzzy", action="store_true",
                    help="with --config: also loose slug matches (marked ~)")
    ap.add_argument("--out", type=Path, default=None, help="also write ranked CSV here")
    args = ap.parse_args(argv)

    if args.source == "coding-agents":
        path = args.csv or CODING_CSV
        rows = load_coding_agents(path)
        score_label = "Index(0-1)"
    else:
        path = args.csv or INTEL_CSV
        rows = load_intelligence(path)
        score_label = "Index"
    if not path.exists():
        raise SystemExit(f"input CSV not found: {path}")
    if not rows:
        raise SystemExit(f"no scored rows in {path}")

    total_ids = 0
    if args.config:
        if not args.config.exists():
            raise SystemExit(f"config not found: {args.config}")
        only = {p.strip() for p in args.only_providers.split(",") if p.strip()}
        # With --config the ranking is restricted to callable routes either
        # way; --free-providers additionally prices those routes at $0.
        rows, unmatched = apply_config(rows, args.config, only,
                                       args.include_fuzzy, args.free_providers)
        total_ids = len(unmatched)
    elif args.free_providers or args.only_providers:
        raise SystemExit("--free-providers/--only-providers need --config")

    gated = [r for r in rows if r["score"] >= args.min_index]
    flags = pareto_flags(gated)
    out = ranked(gated, args.time_worth, args.min_index)
    for r in out:
        r["pareto"] = flags.get(r["name"], (False, False, False))

    shown = out[:args.top]
    print(f"source: {path.name} ({rows[0]['source'] if rows else ''})  "
          f"scored rows: {len(rows)}  above gate ({score_label} >= {args.min_index:g}): "
          f"{len(out)}  time-worth ${args.time_worth:g}/hr"
          + ("  free routes priced $0" if args.free_providers and args.config else ""))
    print()
    header = (f"{'#':>3} {'$+time/task':>11} {'$/min':>8} {'score/$+t':>10} "
              f"{score_label:>11} {'min/task':>9} {'$/task':>9}  "
              f"{'F':>1}{'C':>1}{'K':>1}  model")
    print(header)
    print("-" * len(header))
    for i, r in enumerate(shown, 1):
        f, c, k = r["pareto"]
        flags_s = ("Y" if f else "-") + ("Y" if c else "-") + ("Y" if k else "-")
        route = f" | {r.get('route', '')}" if r.get("route") else ""
        print(f"{i:>3} {fmt(r['cost_plus_time'], '11.3f')} {fmt(r['cost_per_min'], '8.3f')} "
              f"{fmt(r['score_per_all'], '10.3f')} {r['score']:>11.3f} {r['minutes']:>9.2f} "
              f"{fmt(r['cost'], '9.3f')}  {flags_s}  {r['name'][:52]}{route}")
    print()
    print("F/C/K = Pareto: fastest-per-Index / fastest+cheapest+Index / "
          "cheapest-per-Index (among rows above the gate).")
    print("Lower $+time/task is better. score/$+t mixes quality in; "
          "at time-worth 0 it falls back to score/$.")

    if args.out:
        with open(args.out, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["rank", "model", "slug", "score", "minutes_per_task",
                        "cost_per_task_usd", "cost_per_min_usd",
                        "cost_plus_time_usd", "score_per_cost_plus_time",
                        "pareto_fast", "pareto_cost", "pareto_cheap", "route"])
            for i, r in enumerate(out, 1):
                w.writerow([i, r["name"], r["slug"], r["score"], r["minutes"],
                            "" if r["cost"] is None else r["cost"],
                            "" if r["cost_per_min"] is None else r["cost_per_min"],
                            "" if r["cost_plus_time"] is None else r["cost_plus_time"],
                            "" if r["score_per_all"] is None else r["score_per_all"],
                            r["pareto"][0], r["pareto"][1], r["pareto"][2],
                            r.get("route", "")])
        print(f"\nwrote {args.out} ({len(out)} rows)")

    if args.config:
        print(f"\nconfig ids with no scored leaderboard row: {total_ids}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
