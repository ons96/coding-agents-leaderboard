"""Checks for the offline cost+time ranker (cost_time_rank.py).

Fixtures are hand-built rows; expected values are computed by hand from the
site formulas in README "Cost, time and score together":
  cost_per_min   = cost / minutes
  cost_plus_time = cost + minutes * time_worth / 60
  score_per_all  = score / cost_plus_time
"""
import unittest

import cost_time_rank as ctr


def row(name, score, cost, minutes):
    return {"name": name, "slug": name.lower(), "match_key": ctr.norm_slug(name),
            "score": score, "cost": cost, "minutes": minutes, "source": "test"}


class ComboMathTests(unittest.TestCase):
    def test_cost_per_min(self):
        self.assertAlmostEqual(ctr.cost_per_min(4.0, 2.0), 2.0)
        self.assertIsNone(ctr.cost_per_min(4.0, 0.0))
        self.assertIsNone(ctr.cost_per_min(None, 2.0))

    def test_cost_plus_time_prices_waiting(self):
        # $4 token cost + 2 min at $60/hr (= $1/min) = $6 total.
        self.assertAlmostEqual(ctr.cost_plus_time(4.0, 2.0, 60.0), 6.0)
        # At time-worth 0 the blended cost is the token cost alone.
        self.assertAlmostEqual(ctr.cost_plus_time(4.0, 2.0, 0.0), 4.0)

    def test_free_row_at_zero_worth_has_no_score_per_all(self):
        blended = ctr.cost_plus_time(0.0, 5.0, 0.0)
        self.assertEqual(blended, 0.0)
        self.assertIsNone(ctr.score_per_all(50.0, blended))

    def test_score_per_all(self):
        self.assertAlmostEqual(ctr.score_per_all(50.0, 5.0), 10.0)
        self.assertIsNone(ctr.score_per_all(50.0, None))
        self.assertIsNone(ctr.score_per_all(None, 5.0))


class RankedTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            row("Expensive Fast", 60.0, 10.0, 1.0),   # $10 + 1min*$1 = $11
            row("Cheap Slow", 55.0, 1.0, 10.0),       # $1 + 10min*$1 = $11
            row("Free Slow", 40.0, 0.0, 30.0),        # $0 + 30min*$1 = $30
            row("Weak", 5.0, 0.1, 1.0),               # gated out below
        ]

    def test_quality_gate_drops_weak_rows(self):
        out = ctr.ranked(self.rows, 60.0, 30.0)
        self.assertEqual([r["name"] for r in out],
                         ["Expensive Fast", "Cheap Slow", "Free Slow"])

    def test_higher_time_worth_reorders(self):
        # At $600/hr waiting dominates: cheap-slow pays $101, expensive-fast $20.
        out = ctr.ranked(self.rows, 600.0, 30.0)
        self.assertEqual(out[0]["name"], "Expensive Fast")
        self.assertAlmostEqual(out[0]["cost_plus_time"], 20.0)

    def test_free_row_ranks_on_time_alone(self):
        out = ctr.ranked(self.rows, 60.0, 30.0)
        free = next(r for r in out if r["name"] == "Free Slow")
        self.assertEqual(free["cost"], 0.0)
        self.assertAlmostEqual(free["cost_plus_time"], 30.0)
        self.assertEqual(free["cost_per_min"], 0.0)  # free minute costs $0, as on the site


class SpoofGuardTests(unittest.TestCase):
    def test_missing_fields_are_unrankable(self):
        rows = [row("No Cost", 50.0, None, 2.0), row("No Time", 50.0, 1.0, None)]
        out = ctr.ranked(rows, 60.0, 0.0)
        by_name = {r["name"]: r for r in out}
        self.assertIsNone(by_name["No Cost"]["cost_plus_time"])
        self.assertIsNone(by_name["No Time"]["cost_plus_time"])
        # Unrankable rows sort last, never first.
        self.assertEqual(out[-1]["cost_plus_time"], None)


if __name__ == "__main__":
    unittest.main()
