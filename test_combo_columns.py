"""Checks for the cost/time/score combination columns."""
import unittest

import build_site

SPEC = {"score": "index", "time": "minutes", "time_unit": "min",
        "cost": "cost", "complete": ("index",)}


def make_block():
    return {"rows": [{"model": "A", "index": 10, "minutes": 2, "cost": 4}],
            "columns": ["model", "index", "minutes", "cost", "score_per_cost"],
            "labels": {}, "highlights": {},
            "col_groups": {"identity": ["model"], "derived": ["score_per_cost"]},
            "group_order": ["identity", "derived"], "group_labels": {}, "meta": {}}


class ComboColumnsTests(unittest.TestCase):
    def setUp(self):
        self.block = make_block()
        self.assertIs(build_site.add_combo_columns(self.block, SPEC), self.block)

    def test_columns_land_after_score_per_cost(self):
        cols = self.block["columns"]
        at = cols.index("score_per_cost")
        self.assertEqual(cols[at + 1:at + 4],
                         ["cost_per_min", "cost_plus_time", "score_per_all"])

    def test_labels_and_sort_direction(self):
        labels = self.block["labels"]
        for col in ("cost_per_min", "cost_plus_time", "score_per_all"):
            self.assertIn(col, labels)
            self.assertIn(col, self.block["highlights"])
        self.assertEqual(self.block["highlights"]["cost_per_min"], "lower")
        self.assertEqual(self.block["highlights"]["score_per_all"], "higher")

    def test_group_follows_score_per_cost(self):
        self.assertIn("cost_per_min", self.block["col_groups"]["derived"])
        self.assertEqual([g for g, m in self.block["col_groups"].items()
                          if "score_per_all" in m], ["derived"])

    def test_browser_metadata(self):
        self.assertEqual(self.block["combos"],
                         {"cost": ["cost"], "cost_scale": 1, "time": "minutes",
                          "time_unit": "min", "score": "index"})

    def test_cost_pair_has_a_scale(self):
        spec = dict(SPEC, cost=("a", "b"), cost_scale=1000)
        block = make_block()
        build_site.add_combo_columns(block, spec)
        self.assertEqual(block["combos"]["cost"], ["a", "b"])
        self.assertEqual(block["combos"]["cost_scale"], 1000)

    def test_value_rank_at_fifteen_dollars(self):
        # At $15/hr, waiting costs $0.25/min, so blended = cost + minutes/4 and
        # value = index / blended:
        #   A: 10 / (4 + 0.5)     = 2.222
        #   B: 20 / (9 + 1.0)     = 2.000
        #   C:  3 / (0.5 + 0.25)  = 4.000  best value despite the low Index
        #   D: minute value missing -> unranked
        #   E: score missing -> unranked
        #   F: free and instant -> blended 0, never divided by -> unranked
        block = make_block()
        block["rows"] = [
            {"model": "A", "index": 10, "minutes": 2, "cost": 4},
            {"model": "B", "index": 20, "minutes": 4, "cost": 9},
            {"model": "C", "index": 3, "minutes": 1, "cost": 0.5},
            {"model": "D", "index": 30, "minutes": None, "cost": 1},
            {"model": "E", "index": None, "minutes": 1, "cost": 1},
            {"model": "F", "index": 50, "minutes": 0, "cost": 0},
        ]
        build_site.add_combo_columns(block, SPEC)
        ranks = {r["model"]: r["value_rank"] for r in block["rows"]}
        self.assertEqual(ranks, {"A": 2, "B": 3, "C": 1,
                                 "D": None, "E": None, "F": None})

    def test_value_rank_seconds_and_cost_scale(self):
        # Seconds convert to minutes and the cost pair is de-scaled before
        # blending: blended = 2000/1000 + 30min x 0.25 = 2 + 7.5 = 9.5.
        spec = dict(SPEC, time="seconds", time_unit="sec",
                    cost=("a", "b"), cost_scale=1000)
        block = make_block()
        block["rows"] = [
            {"model": "A", "index": 19, "seconds": 1800, "a": 1000, "b": 1000},
            {"model": "B", "index": 10, "seconds": 60, "a": 500, "b": 500},
        ]
        build_site.add_combo_columns(block, spec)
        ranks = {r["model"]: r["value_rank"] for r in block["rows"]}
        # A: 19/9.5 = 2.0 ; B: 10/(1 + 0.25) = 8.0 -> B first.
        self.assertEqual(ranks, {"A": 2, "B": 1})

    def test_no_cost_means_no_combo_columns(self):
        spec = {k: v for k, v in SPEC.items() if k != "cost"}
        original = make_block()
        self.assertIs(build_site.add_combo_columns(original, spec), original)
        self.assertNotIn("cost_per_min", original["columns"])
        self.assertNotIn("combos", original)


if __name__ == "__main__":
    unittest.main()
