"""The intel extractor must survive AA moving the manifest and reshaping the payload.

On 2026-12-12 the extractor died twice against real data:

  ERROR: manifest not found in page HTML (site changed?)      (intelligence-index page)
  TypeError: list indices must be integers or slices, not str (leaderboards page)

The manifest now lives on /leaderboards/models and the decrypted JSON is a bare
list. Slugs are gone too, so published slugs are reused by model name.
"""
import csv
from pathlib import Path

import json

from intel_index_full_extract import (
    _slugify,
    assign_slugs,
    load_known_slugs,
    models_from_page,
    models_from_payload,
    models_from_rsc,
)


def test_models_from_payload_accepts_dict_and_list():
    row = {"name": "Model One"}
    assert models_from_payload({"models": [row]}) == [row]
    assert models_from_payload({"data": [row]}) == [row]
    assert models_from_payload([row]) == [row]


def test_models_from_payload_rejects_unknown_shapes():
    assert models_from_payload({}) == []
    assert models_from_payload({"something": "else"}) == []
    assert models_from_payload("nonsense") == []


def test_slugify_is_ascii_and_dashed():
    assert _slugify("GLM-4.5V (Non-reasoning)") == "glm-4-5v-non-reasoning"
    assert _slugify("  ") == ""


def test_assign_slugs_reuses_published_slug_and_derives_new_ones():
    rows = [{"name": "Claude Fable 5.2 (Max, Default Fallback)"}, {"name": "Brand New Model"}]
    assign_slugs(rows, {"Claude Fable 5.2 (Max, Default Fallback)": "claude-fable-5-2"})
    assert rows[0]["slug"] == "claude-fable-5-2"
    assert rows[1]["slug"] == "brand-new-model"


def test_assign_slugs_makes_collisions_unique_and_fills_creator():
    rows = [{"name": "Same"}, {"name": "Same"}, {"name": "X", "modelCreatorName": "Acme"}]
    assign_slugs(rows)
    assert [r["slug"] for r in rows] == ["same", "same-2", "x"]
    assert rows[2]["creator"] == "Acme"


def test_load_known_slugs_reads_previous_csv(tmp_path):
    path = tmp_path / "intel.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["name", "slug"])
        w.writeheader()
        w.writerow({"name": "Model One", "slug": "model-one"})
    assert load_known_slugs(path) == {"Model One": "model-one"}


def _rsc_page(models):
    payload = json.dumps({"initialModels": models})
    return 'self.__next_f.push([1,' + json.dumps(payload) + '])'


def test_models_from_rsc_reads_initial_models():
    html = _rsc_page([{
        "id": "u1",
        "name": "GLM-5.3-Flash (Max)",
        "release": {"slug": "glm-5-3-flash", "name": "GLM-5.3-Flash"},
        "intelligenceIndex": 25.9,
        "intelligenceIndexTimePerTask": 2227.2,
        "intelligenceIndexCostPerTask": 0.8,
        "modelCreatorName": "Z.ai",
        "scores": {"x": 1},
    }])
    rows = models_from_rsc(html)
    assert len(rows) == 1
    row = rows[0]
    assert row["name"] == "GLM-5.3-Flash (Max)"
    assert row["creator"] == "Z.ai"
    assert row["intelligenceIndex"] == 25.9
    assert row["intelligenceIndexTimePerTask"] == 2227.2
    assert row["release"]["slug"] == "glm-5-3-flash"
    assert "slug" not in row


def test_models_from_rsc_tolerates_brackets_and_quotes_in_strings():
    html = _rsc_page([{
        "name": 'Model [beta] "x"',
        "intelligenceIndex": 10,
        "release": {"slug": "model", "name": "Model"},
    }])
    rows = models_from_rsc(html)
    assert [r["name"] for r in rows] == ['Model [beta] "x"']


def test_models_from_page_falls_back_to_rsc_without_manifest():
    html = _rsc_page([{"name": "M", "intelligenceIndex": 5,
                      "release": {"slug": "m", "name": "M"}}])
    rows, source = models_from_page(html)
    assert source == "rsc-initialModels"
    assert len(rows) == 1


def test_load_known_slugs_missing_file(tmp_path):
    assert load_known_slugs(tmp_path / "absent.csv") == {}
