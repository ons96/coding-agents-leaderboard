"""Checks for the #898 table normalization pass."""
import unittest

import build_site


def make_block():
    return {
        "rows": [
            {"model": "A", "slug": "b", "score_per_minute": 1.2},
            {"model": "B", "slug": "c", "score_per_minute": 3.0},
            {"model": "C", "slug": "a", "score_per_minute": 1.2},
            {"model": "D", "slug": "d", "score_per_minute": None},
            {"model": "E", "slug": "e"},
            {"model": "F", "slug": "f", "score_per_minute": 0},
        ],
        "columns": ["model", "creator", "score_per_minute", "intelligenceIndex"],
        "labels": {"model": "Model", "creator": "Creator", "score_per_minute": "Score/min"},
        "highlights": {"score_per_minute": "higher"},
        "col_groups": {
            "identity": ["model", "creator"],
            "derived": ["intelligenceIndex", "score_per_minute"],
        },
    }


class NormalizeBlockTests(unittest.TestCase):
    def setUp(self):
        self.block = make_block()
        build_site._normalize_block(self.block)

    def test_creator_removed_and_score_first(self):
        self.assertEqual(self.block["columns"],
                         ["score_per_minute", "model", "intelligenceIndex"])
        self.assertNotIn("creator", self.block["columns"])

    def test_scored_rows_sorted_descending_ties_by_slug(self):
        models = [r["model"] for r in self.block["rows"]]
        self.assertEqual(models, ["B", "C", "A", "F", "D", "E"])

    def test_unscored_rows_stay_last_in_original_order(self):
        rows = self.block["rows"]
        self.assertEqual([r["model"] for r in rows[4:]], ["D", "E"])

    def test_labels_and_group_creator_removed(self):
        self.assertNotIn("creator", self.block["labels"])
        self.assertEqual(self.block["col_groups"]["identity"], ["model"])
        self.assertEqual(self.block["col_groups"]["derived"],
                         ["score_per_minute", "intelligenceIndex"])

    def test_group_score_moves_first_without_creator(self):
        block = make_block()
        block["col_groups"]["identity"] = ["creator", "score_per_minute", "model"]
        build_site._normalize_block(block)
        self.assertEqual(block["col_groups"]["identity"],
                         ["score_per_minute", "model"])

    def test_no_score_column_keeps_row_order(self):
        block = {
            "rows": [{"model": "A"}, {"model": "B"}],
            "columns": ["model", "creator"],
            "labels": {"creator": "Creator"},
            "col_groups": {"identity": ["model", "creator"]},
        }
        build_site._normalize_block(block)
        self.assertEqual(block["columns"], ["model"])
        self.assertEqual([r["model"] for r in block["rows"]], ["A", "B"])
        self.assertEqual(block["col_groups"]["identity"], ["model"])


if __name__ == "__main__":
    unittest.main()
