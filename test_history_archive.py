"""Tests for the historical AA archive (src/archive.py, src/reconstruct.py,
history_archive.py and src/aa_api.py).

All CSV/API/HTML payloads built inline are synthetic fixtures that exercise
parsing and storage logic. The one real historical payload used is the
committed Wayback snapshot under data/archive/raw/wayback/, which is genuine
archived AA data.
"""
import csv
import gzip
import json
from pathlib import Path

import pytest

from src import aa_api, archive, reconstruct
from src.agentic_scraper import parse_models
from src.scraper import parse_agents

ROOT = Path(__file__).resolve().parent
WAYBACK_DIR = ROOT / "data" / "archive" / "raw" / "wayback"

INTEL_COLUMNS = [
    "slug", "name", "creator", "releaseDate", "intelligenceIndex", "intelligenceIndexIsEstimated",
    "intelligenceIndexCostPerTask", "intelligenceIndexTimePerTask", "price1mInputTokens",
    "price1mOutputTokens", "cacheHitPrice", "outputSpeed", "est_cost_per_task_usd",
    "est_time_per_task_min", "canonicalEvalTokenCounts", "deprecated", "scores",
]


@pytest.fixture()
def conn(tmp_path):
    c = archive.connect(tmp_path / "archive.db")
    archive.init_db(c)
    yield c
    c.close()


def _intel_csv(rows: list[dict]) -> bytes:
    import io
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=INTEL_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row.get(k, "") for k in INTEL_COLUMNS})
    return buf.getvalue().encode()


def _ingest(conn, rows: list[dict], *, collected_at: str, source_url: str = "test://intel",
            source: str = "aa_website", provenance: str = archive.PROVENANCE_OFFICIAL_WEBSITE):
    return archive.ingest_dataset(
        conn, "intelligence_index", _intel_csv(rows), source=source, source_url=source_url,
        collected_at=collected_at, provenance=provenance,
    )


def _obs(conn, model_id: str):
    return conn.execute(
        "SELECT * FROM observations WHERE model_id=? ORDER BY measured_at, id", (model_id,)
    ).fetchall()


# --------------------------------------------------------------------------- #
# Identity parsing
# --------------------------------------------------------------------------- #

def test_model_version_identification():
    version, variant = archive.parse_model_identity("Claude Opus 4.5 (xhigh)", effort="reasoning")
    assert version == "4.5"
    assert variant and "xhigh" in variant and "reasoning" in variant
    version, variant = archive.parse_model_identity("Claude Sonnet 4-5", suffix="low")
    assert version == "4.5"
    assert variant == "low"
    assert archive.parse_model_identity("") == (None, None)


def test_benchmark_version_identification():
    assert archive.parse_benchmark_version("terminalbench-4-1") == ("terminalbench", "4.1")
    assert archive.parse_benchmark_version("mmmu-pro-v2") == ("mmmu-pro", "v2")
    assert archive.parse_benchmark_version("gpqa-diamond") == ("gpqa-diamond", None)
    # A new benchmark version gets its own benchmark_version key, never merged.
    assert archive.parse_benchmark_version("terminalbench-4-1") != archive.parse_benchmark_version("terminalbench-4-2")


# --------------------------------------------------------------------------- #
# Website extraction
# --------------------------------------------------------------------------- #

def test_parse_models_extracts_prices_speed_and_slug():
    row = {
        "id": "m1", "slug": "model-one", "name": "Model One",
        "creator": {"name": "Acme", "slug": "acme"},
        "intelligenceIndex": 42.0, "costPerTask": {"cost": {"total": 1.5}},
        "outputTokensPerTask": {"cost": {"output": 300}},
        "price1mInputTokens": 0.5, "price1mOutputTokens": 3.0, "cacheHitPrice": 0.05,
        "outputSpeed": 120.0, "deprecated": True,
    }
    payload = json.dumps({"initialModels": [row]}).replace("\\", "\\\\").replace('"', '\\"')
    html = f'<script>self.__next_f.push([1,"{payload}"])</script>'
    [model] = parse_models(html)
    assert model["slug"] == "model-one"
    assert model["cost_per_task_usd"] == 1.5
    assert model["output_tokens"] == 300
    assert model["input_price_per_1m"] == 0.5
    assert model["output_price_per_1m"] == 3.0
    assert model["cache_hit_price_per_1m"] == 0.05
    assert model["output_speed_tps"] == 120.0
    assert model["deprecated"] is True


def test_parse_agents_on_committed_wayback_snapshot():
    files = sorted(WAYBACK_DIR.glob("coding_agents_*.html.gz"))
    assert files, "committed wayback snapshot is missing"
    html = gzip.decompress(files[-1].read_bytes()).decode("utf-8", errors="replace")
    rows = parse_agents(html)
    assert len(rows) > 10
    assert all("model" in r and "index_score" in r for r in rows)
    assert any(r.get("cost_per_task_usd") is not None for r in rows)


# --------------------------------------------------------------------------- #
# Snapshot preservation and duplicate prevention
# --------------------------------------------------------------------------- #

def test_snapshot_preservation_keeps_retired_models_and_history(conn):
    old_rows = [
        {"slug": "model-a", "name": "Model A", "intelligenceIndex": 50.0,
         "intelligenceIndexCostPerTask": 1.0, "intelligenceIndexTimePerTask": 100.0},
        {"slug": "model-b", "name": "Model B", "intelligenceIndex": 40.0,
         "intelligenceIndexCostPerTask": 2.0, "intelligenceIndexTimePerTask": 200.0},
    ]
    _ingest(conn, old_rows, collected_at="2026-01-01T00:00:00+00:00")
    # Model B disappears from the catalogue; Model A changes score and price.
    new_rows = [
        {"slug": "model-a", "name": "Model A", "intelligenceIndex": 60.0,
         "intelligenceIndexCostPerTask": 0.8, "intelligenceIndexTimePerTask": 90.0},
    ]
    _ingest(conn, new_rows, collected_at="2026-06-01T00:00:00+00:00")

    models = {r["model_id"]: r for r in conn.execute("SELECT * FROM models")}
    assert set(models) == {"model-a", "model-b"}, "a disappeared model must not be deleted"
    assert models["model-b"]["last_seen"] == "2026-01-01T00:00:00+00:00"
    a_obs = _obs(conn, "model-a")
    assert [r["intelligence_score"] for r in a_obs] == [50.0, 60.0]
    assert [r["cost_per_task_usd"] for r in a_obs] == [1.0, 0.8]
    b_obs = _obs(conn, "model-b")
    assert len(b_obs) == 1, "historical measurements of a retired model stay"

    export = archive.build_model_rows(conn)
    by_id = {r["model_id"]: r for r in export}
    assert by_id["model-b"]["status"] == "retired"
    assert by_id["model-a"]["status"] == "active"


def test_duplicate_snapshot_and_unchanged_observations_are_not_repeated(conn):
    rows = [
        {"slug": "model-a", "name": "Model A", "intelligenceIndex": 50.0,
         "intelligenceIndexCostPerTask": 1.0, "intelligenceIndexTimePerTask": 100.0},
        {"slug": "model-b", "name": "Model B", "intelligenceIndex": 40.0,
         "intelligenceIndexCostPerTask": 2.0, "intelligenceIndexTimePerTask": 200.0},
    ]
    first = _ingest(conn, rows, collected_at="2026-01-01T00:00:00+00:00")
    again = _ingest(conn, rows, collected_at="2026-01-02T00:00:00+00:00")
    assert first["created"] is True
    assert again["created"] is False, "identical content is the same snapshot"
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 2

    # Same content seen through another source (git replay) is not duplicated.
    regit = _ingest(conn, rows, collected_at="2026-01-03T00:00:00+00:00",
                    source_url="git:abc:data/intel.csv", source="git_history")
    assert regit["created"] is False
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 2

    # One changed model inserts exactly one new observation.
    changed = [dict(rows[0], intelligenceIndexCostPerTask=1.5), rows[1]]
    third = _ingest(conn, changed, collected_at="2026-01-04T00:00:00+00:00")
    assert third["created"] is True
    assert third["rows"] == 1
    assert [r["cost_per_task_usd"] for r in _obs(conn, "model-a")] == [1.0, 1.5]


def test_backfill_after_newer_snapshot_does_not_duplicate(conn):
    """Importing git history after the current snapshot stays deduplicated."""
    rows = [{"slug": "model-a", "name": "Model A", "intelligenceIndex": 50.0,
             "intelligenceIndexCostPerTask": 1.0, "intelligenceIndexTimePerTask": 100.0}]
    _ingest(conn, rows, collected_at="2026-12-01T00:00:00+00:00")
    _ingest(conn, rows, collected_at="2026-09-01T00:00:00+00:00",
            source_url="git:old:data/intel.csv", source="git_history")
    _ingest(conn, rows, collected_at="2026-09-02T00:00:00+00:00",
            source_url="git:older:data/intel.csv", source="git_history")
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1


def test_benchmark_version_change_does_not_overwrite_previous_scores(conn):
    payload_v1 = {
        "coding_agent_index_version": "v1.0",
        "data": [{
            "model": "Model A", "agent": "Harness X", "coding_agent_index": 55.0,
            "cost_per_task": 1.2, "time_per_task_seconds": 300.0,
            "evaluations": [{"slug": "terminalbench-4-1", "score": 30.0}],
        }],
    }
    payload_v2 = {
        "coding_agent_index_version": "v2.0",
        "data": [{
            "model": "Model A", "agent": "Harness X", "coding_agent_index": 70.0,
            "cost_per_task": 1.1, "time_per_task_seconds": 250.0,
            "evaluations": [{"slug": "terminalbench-4-2", "score": 45.0}],
        }],
    }
    for payload, when in ((payload_v1, "2026-10-01T00:00:00+00:00"),
                          (payload_v2, "2026-11-01T00:00:00+00:00")):
        content = json.dumps(payload).encode()
        snap, _ = archive.record_snapshot(
            conn, source="aa_api", dataset="api_coding_agents", source_url="test://api",
            collected_at=when, content=content, provenance=archive.PROVENANCE_OFFICIAL_API,
            row_count=1, parser="aa_api",
        )
        archive.ingest_api_coding_agents(conn, payload, snap, measured_at=when, source_url="test://api")
    conn.commit()

    scores = conn.execute(
        "SELECT benchmark, benchmark_version, score FROM benchmark_scores ORDER BY benchmark_version"
    ).fetchall()
    assert [(r["benchmark"], r["benchmark_version"], r["score"]) for r in scores] == [
        ("terminalbench-4-1", "4.1", 30.0),
        ("terminalbench-4-2", "4.2", 45.0),
    ]
    obs = _obs(conn, "model-a")
    assert [r["benchmark_version"] for r in obs] == ["v1.0", "v2.0"]
    versions = {(r["benchmark"], r["benchmark_version"]): r for r in archive.build_version_rows(conn)}
    v41 = versions[("terminalbench-4-1", "4.1")]
    assert v41["other_versions_in_family"] == "4.2"
    assert v41["directly_comparable"] != "yes"
    assert "not directly comparable" in v41["comparability_note"].lower()
    rows = archive.build_score_rows(conn)
    assert {r["comparable_group"] for r in rows} == {"terminalbench@4.1", "terminalbench@4.2"}


# --------------------------------------------------------------------------- #
# Cost and time reconstruction
# --------------------------------------------------------------------------- #

def test_cost_reconstruction_uses_tokens_and_list_prices():
    res = reconstruct.reconstruct_cost_per_task(
        input_tokens=1_000_000, cached_input_tokens=400_000, output_tokens=100_000,
        input_price_per_1m=2.0, output_price_per_1m=10.0, cache_hit_price_per_1m=0.5,
    )
    # 0.6M uncached * 2 + 0.4M cached * 0.5 + 0.1M output * 10 = 1.2 + 0.2 + 1.0
    assert res["value"] == pytest.approx(2.4)
    method = res["methodology"]
    assert method["official_aa_measurement"] is False
    assert method["kind"] == "reconstructed"
    assert method["inputs"]["input_price_per_1m"] == 2.0
    assert method["assumptions"]


def test_cost_reconstruction_without_cache_price_falls_back_to_input_price():
    res = reconstruct.reconstruct_cost_per_task(
        input_tokens=1_000_000, cached_input_tokens=500_000, output_tokens=0,
        input_price_per_1m=4.0, output_price_per_1m=8.0,
    )
    assert res["value"] == pytest.approx(4.0)
    assert any("cache-hit price" in a for a in res["methodology"]["assumptions"])


def test_cost_reconstruction_separate_reasoning_tokens():
    res = reconstruct.reconstruct_cost_per_task(
        input_tokens=0, output_tokens=1_000_000, reasoning_tokens=1_000_000,
        input_price_per_1m=1.0, output_price_per_1m=6.0, output_includes_reasoning=False,
    )
    assert res["value"] == pytest.approx(12.0)


def test_time_reconstruction_and_missing_inputs():
    res = reconstruct.reconstruct_time_per_task(
        output_tokens=3_000, output_tokens_per_second=25.0, overhead_sec=2.0,
    )
    assert res["value"] == pytest.approx(122.0)
    assert res["methodology"]["official_aa_measurement"] is False

    missing = reconstruct.reconstruct_cost_per_task(input_tokens=10, output_tokens=None,
                                                    input_price_per_1m=None, output_price_per_1m=1.0)
    assert missing["value"] is None
    assert set(missing["methodology"]["missing"]) == {"output_tokens", "input_price_per_1m"}

    no_speed = reconstruct.reconstruct_time_per_task(output_tokens=100, output_tokens_per_second=0)
    assert no_speed["value"] is None
    assert no_speed["methodology"]["missing"] == ["output_tokens_per_second"]
    assert reconstruct.missing_inputs_for("time_per_task_sec", {"output_tokens": 1}) == ["output_speed_tps"]


# --------------------------------------------------------------------------- #
# Provenance and missing-data handling
# --------------------------------------------------------------------------- #

def test_provenance_distinguishes_measured_reconstructed_and_estimated(conn):
    snap, _ = archive.record_snapshot(
        conn, source="t", dataset="test", source_url="u", collected_at="2026-01-01T00:00:00+00:00",
        content=b"test", provenance=archive.PROVENANCE_OFFICIAL_WEBSITE, row_count=2, parser="test",
    )
    for mid in ("m-measured", "m-recon", "m-bad"):
        archive.upsert_model(conn, mid, name=mid, measured_at="2026-01-01T00:00:00+00:00")
    # Measured coding-agent value
    archive.insert_observation(
        conn, snap, "m-measured", measured_at="2026-01-01T00:00:00+00:00", source="t", source_url="u",
        provenance=archive.PROVENANCE_OFFICIAL_WEBSITE, benchmark="artificial_analysis_intelligence_index",
        cost_per_task_usd=1.0, cost_type="measured",
    )
    # Reconstructed value with methodology
    ok = archive.insert_observation(
        conn, snap, "m-recon", measured_at="2026-01-01T00:00:00+00:00", source="t", source_url="u",
        provenance=archive.PROVENANCE_RECONSTRUCTED, benchmark="artificial_analysis_intelligence_index",
        cost_per_task_usd=0.5, cost_type="reconstructed", confidence="low",
        methodology={"estimator": "reconstruct-1", "kind": "reconstructed"},
    )
    assert ok is True
    # Unknown provenance is rejected
    with pytest.raises(ValueError):
        archive.insert_observation(
            conn, snap, "m-bad", measured_at="2026-01-01T00:00:00+00:00", source="t", source_url="u",
            provenance="guessed", benchmark="b",
        )
    rows = {r["model_id"]: r for r in archive.build_model_rows(conn)}
    assert rows["m-measured"]["cost_type"] == "measured"
    assert rows["m-measured"]["has_measured_cost"] == 1
    assert rows["m-recon"]["cost_type"] == "reconstructed"
    assert rows["m-recon"]["has_measured_cost"] == 0
    assert rows["m-recon"]["has_reconstructed_cost"] == 1
    assert rows["m-recon"]["cost_source"] == "archive"


def test_intel_estimate_fields_are_labelled_reconstructed_or_estimated(conn):
    rows = [
        {"slug": "with-tokens", "name": "With Tokens", "intelligenceIndex": 30.0,
         "est_cost_per_task_usd": 1.0, "est_time_per_task_min": 2.0,
         "price1mInputTokens": 1.0, "price1mOutputTokens": 2.0,
         "canonicalEvalTokenCounts": '{"input":1000,"output":1000}'},
        {"slug": "legacy-est", "name": "Legacy Est", "intelligenceIndex": 20.0,
         "est_cost_per_task_usd": 0.7, "est_time_per_task_min": 1.5},
    ]
    _ingest(conn, rows, collected_at="2026-01-01T00:00:00+00:00")
    obs = {r["model_id"]: r for r in conn.execute("SELECT * FROM observations")}
    rec = obs["with-tokens"]
    # The row carries a measured index plus estimated cost/time.  Provenance
    # stays the source; the per-field type and methodology mark the estimates.
    assert rec["intelligence_type"] == "measured"
    assert rec["cost_type"] == "reconstructed"
    assert rec["time_type"] == "reconstructed"
    assert rec["time_per_task_sec"] == pytest.approx(120.0)
    method = json.loads(rec["methodology"])
    assert method["official_aa_measurement"] is False
    assert method["kind"] == "reconstructed"
    legacy = obs["legacy-est"]
    # Measured index, estimated cost/time: the field type and methodology say so.
    assert legacy["intelligence_type"] == "measured"
    assert legacy["cost_type"] == "estimated"
    assert legacy["cost_per_task_usd"] == pytest.approx(0.7)
    assert json.loads(legacy["methodology"])["kind"] == "estimated"

    # A row with no measured field at all carries estimated provenance.
    _ingest(conn, [{"slug": "only-est", "name": "Only Est",
                    "est_cost_per_task_usd": 0.3, "est_time_per_task_min": 0.5}],
            collected_at="2026-01-02T00:00:00+00:00")
    only = conn.execute("SELECT * FROM observations WHERE model_id='only-est'").fetchone()
    assert only["provenance"] == "estimated"
    assert only["cost_type"] == "estimated"


def test_missing_data_recovery_marks_recovered_reconstructed_unavailable(conn):
    # Snapshot 1 (older): model-hist had a measured value that is gone later.
    _ingest(conn, [
        {"slug": "model-hist", "name": "Hist", "intelligenceIndex": 10.0,
         "intelligenceIndexCostPerTask": 3.0, "intelligenceIndexTimePerTask": 50.0},
    ], collected_at="2026-03-01T00:00:00+00:00", source_url="git:old")
    # Latest snapshot (API payload): three models with no measured cost/time.
    # model-recon has token counts, list prices and output speed, so it can be
    # reconstructed; model-hist is recovered from archive history; model-empty
    # has nothing.
    payload = {
        "intelligence_index_version": "5.0.2",
        "data": [
            {"slug": "model-hist", "name": "Hist", "model_creator": {"name": "A"},
             "evaluations": {"artificial_analysis_intelligence_index": 12.0}},
            {"slug": "model-recon", "name": "Recon", "model_creator": {"name": "A"},
             "evaluations": {"artificial_analysis_intelligence_index": 20.0},
             "pricing": {"price_1m_input_tokens": 2.0, "price_1m_output_tokens": 10.0},
             "performance_v3": {"median_output_tokens_per_second": 50.0},
             "artificial_analysis_intelligence_index_token_counts": {
                 "input": 1_000_000, "output": 1_000_000}},
            {"slug": "model-empty", "name": "Empty", "model_creator": {"name": "A"},
             "evaluations": {"artificial_analysis_intelligence_index": 5.0}},
        ],
    }
    content = json.dumps(payload).encode()
    snap, _ = archive.record_snapshot(
        conn, source="aa_api", dataset="api_models", source_url="test://api",
        collected_at="2026-06-01T00:00:00+00:00", content=content,
        provenance=archive.PROVENANCE_OFFICIAL_API, row_count=3, parser="aa_api",
    )
    archive.ingest_api_models(conn, payload, snap, measured_at="2026-06-01T00:00:00+00:00",
                              source_url="test://api")
    conn.commit()

    summary = archive.resolve_missing(conn)
    assert summary["checked"] == 6
    assert summary["recovered"] == 2    # cost + time for model-hist from archive history
    assert summary["reconstructed"] == 2  # cost + time for model-recon from its token/price/speed inputs
    assert summary["unavailable"] == 2  # cost + time for model-empty
    missing = {(r["model_id"], r["metric"]): r for r in conn.execute("SELECT * FROM missing_data")}
    assert missing[("model-hist", "cost_per_task_usd")]["status"] == "recovered"
    assert "snapshot" in missing[("model-hist", "cost_per_task_usd")]["recovered_from"]
    assert missing[("model-recon", "cost_per_task_usd")]["status"] == "reconstructed"
    assert missing[("model-recon", "time_per_task_sec")]["status"] == "reconstructed"
    assert "not an AA measurement" in missing[("model-recon", "cost_per_task_usd")]["note"]
    assert missing[("model-empty", "cost_per_task_usd")]["status"] == "unavailable"
    assert "missing" in missing[("model-empty", "cost_per_task_usd")]["note"]
    # The reconstructed value is a separate observation with its methodology.
    recon_obs = conn.execute(
        "SELECT * FROM observations WHERE model_id='model-recon' AND cost_type='reconstructed'"
    ).fetchone()
    assert recon_obs["cost_per_task_usd"] == pytest.approx(12.0)
    assert json.loads(recon_obs["methodology"])["official_aa_measurement"] is False
    # Latest observation for model-hist still lacks measured cost; history is not rewritten.
    latest = conn.execute(
        "SELECT o.* FROM observations o WHERE o.model_id='model-hist' ORDER BY o.measured_at DESC LIMIT 1"
    ).fetchone()
    assert latest["cost_per_task_usd"] is None
    hist = conn.execute(
        "SELECT o.* FROM observations o WHERE o.model_id='model-hist' ORDER BY o.measured_at ASC LIMIT 1"
    ).fetchone()
    assert hist["cost_per_task_usd"] == 3.0


# --------------------------------------------------------------------------- #
# Official AA API parsing and failure handling
# --------------------------------------------------------------------------- #

API_MODELS_PAYLOAD = {
    "intelligence_index_version": "5.0.2",
    "pagination": {"has_more": False},
    "data": [{
        "slug": "api-model-1", "name": "API Model 1", "release_date": "2026-11-01",
        "reasoning_model": True, "model_creator": {"name": "Acme"},
        "evaluations": {
            "artificial_analysis_intelligence_index": 68.5,
            "terminalbench-4-1": 42.0,
        },
        "pricing": {"price_1m_input_tokens": 1.5, "price_1m_output_tokens": 9.0,
                    "price_1m_cache_hit_tokens": 0.15},
        "performance_v3": {"median_output_tokens_per_second": 88.0},
        "artificial_analysis_intelligence_index_cost": {"cost_per_task_usd": 0.42},
        "artificial_analysis_intelligence_index_token_counts": {
            "input": 12000, "cached_input": 4000, "output": 3000, "reasoning": 900,
        },
    }],
}


def test_api_models_payload_parsing(conn):
    content = json.dumps(API_MODELS_PAYLOAD).encode()
    snap, _ = archive.record_snapshot(
        conn, source="aa_api", dataset="api_models", source_url="test://api/models",
        collected_at="2026-12-01T00:00:00+00:00", content=content,
        provenance=archive.PROVENANCE_OFFICIAL_API, row_count=1, parser="aa_api",
    )
    archive.ingest_api_models(conn, API_MODELS_PAYLOAD, snap, measured_at="2026-12-01T00:00:00+00:00",
                              source_url="test://api/models")
    conn.commit()
    [obs] = _obs(conn, "api-model-1")
    assert obs["provenance"] == "official_aa_api"
    assert obs["intelligence_score"] == 68.5
    assert obs["index_version"] == "v5.0.2"
    assert obs["cost_per_task_usd"] == 0.42
    assert obs["cost_type"] == "measured"
    assert obs["input_tokens"] == 12000 and obs["cached_input_tokens"] == 4000
    assert obs["output_tokens"] == 3000 and obs["reasoning_tokens"] == 900
    assert obs["input_price_per_1m"] == 1.5 and obs["output_price_per_1m"] == 9.0
    assert obs["cache_hit_price_per_1m"] == 0.15
    assert obs["output_speed_tps"] == 88.0
    score = conn.execute("SELECT * FROM benchmark_scores WHERE benchmark='terminalbench-4-1'").fetchone()
    assert score["score"] == 42.0 and score["benchmark_version"] == "4.1"


class _StubClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def fetch_paginated(self, path, *, max_pages=20):
        self.calls.append(path)
        value = self.responses.get(path)
        if isinstance(value, Exception):
            raise value
        return value


def test_api_collect_falls_back_to_free_models_and_tolerates_tier_errors():
    client = _StubClient({
        "/api/v2/language/models": aa_api.AAAPIError("HTTP 403", status=403),
        "/api/v2/language/models/free": {"data": [{"slug": "free-1"}]},
        "/api/v2/language/agents/coding": aa_api.AAAPIError("HTTP 403", status=403),
        "/api/v2/language/decision": {"data": []},
    })
    results = aa_api.collect(client)
    assert client.calls[:2] == ["/api/v2/language/models", "/api/v2/language/models/free"]
    assert results["models"]["ok"] is True and results["models"]["endpoint"].endswith("/free")
    assert results["coding_agents"]["ok"] is False and results["coding_agents"]["status"] == 403
    assert results["decision"]["ok"] is True


def test_api_collect_handles_401_without_raising():
    err = aa_api.AAAPIError("HTTP 401", status=401)
    client = _StubClient({
        "/api/v2/language/models": err, "/api/v2/language/models/free": err,
        "/api/v2/language/agents/coding": err, "/api/v2/language/decision": err,
    })
    results = aa_api.collect(client)
    assert all(not r["ok"] and r["status"] == 401 for r in results.values())
    assert results["models"]["payload"] is None


def test_api_save_and_ingest_writes_raw_and_deduplicates(conn, tmp_path):
    raw_dir = tmp_path / "raw"
    results = {
        "models": {"endpoint": "/api/v2/language/models", "ok": True, "status": 200,
                   "payload": API_MODELS_PAYLOAD, "error": None},
        "coding_agents": {"endpoint": "/api/v2/language/agents/coding", "ok": False, "status": 403,
                          "payload": None, "error": "HTTP 403"},
    }
    first = aa_api.save_and_ingest(conn, results, raw_dir=raw_dir, root=tmp_path,
                                   collected_at="2026-12-01T00:00:00+00:00")
    assert first["models"]["created"] is True
    assert first["coding_agents"]["ok"] is False
    raw_path = Path(first["models"]["raw_path"])
    if not raw_path.is_absolute():
        raw_path = tmp_path / raw_path
    assert raw_path.exists() and raw_path.suffix == ".gz"
    assert gzip.decompress(raw_path.read_bytes())
    manifest = archive.load_raw_manifest(raw_dir)
    assert any(m["raw_path"].endswith(".json.gz") and m["dataset"] == "api_models" for m in manifest)

    second = aa_api.save_and_ingest(conn, results, raw_dir=raw_dir, root=tmp_path,
                                    collected_at="2026-12-02T00:00:00+00:00")
    assert second["models"]["created"] is False
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1


def test_aa_api_collect_skips_without_key(monkeypatch, capsys):
    import aa_api_collect
    monkeypatch.delenv("AA_API_KEY", raising=False)
    assert aa_api_collect.main([]) == 0
    assert "AA_API_KEY" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# Collection failures and recovery
# --------------------------------------------------------------------------- #

def test_import_raw_handles_missing_corrupt_and_good_files(conn, tmp_path):
    import history_archive
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    good_src = sorted(WAYBACK_DIR.glob("coding_agents_*.html.gz"))[-1]
    good_rel = "raw/wayback/test.html.gz"
    (tmp_path / "raw" / "wayback").mkdir(parents=True)
    (tmp_path / good_rel).write_bytes(good_src.read_bytes())
    (tmp_path / "raw" / "wayback" / "bad.html.gz").write_bytes(b"not gzip")
    manifest = raw_dir / "manifest.jsonl"
    entries = [
        {"raw_path": "raw/wayback/missing.html.gz", "source": "wayback", "dataset": "coding_agents",
         "source_url": "u", "collected_at": "2026-05-11T18:52:33+00:00",
         "provenance": "historical_aa_archive", "parser": "parse_agents"},
        {"raw_path": "raw/wayback/bad.html.gz", "source": "wayback", "dataset": "coding_agents",
         "source_url": "u", "collected_at": "2026-05-11T18:52:33+00:00",
         "provenance": "historical_aa_archive", "parser": "parse_agents"},
        {"raw_path": good_rel, "source": "wayback", "dataset": "coding_agents",
         "source_url": "https://web.archive.org/web/20261201010035/https://artificialanalysis.ai/agents/coding-agents",
         "collected_at": "2026-12-01T01:00:35+00:00",
         "provenance": "historical_aa_archive", "parser": "parse_agents"},
    ]
    manifest.write_text("\n".join(json.dumps(e) for e in entries) + "\n")

    results = history_archive.import_raw(conn, raw_dir=raw_dir, root=tmp_path)
    statuses = [r["status"] for r in results]
    assert statuses == ["missing_file", "error", "ingested"]
    assert results[2]["rows"] > 0
    # A second run is a no-op (snapshot already stored by content hash).
    again = history_archive.import_raw(conn, raw_dir=raw_dir, root=tmp_path)
    assert again[2]["status"] == "exists"
    assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 1


def test_manifest_registration_is_idempotent(tmp_path):
    raw_dir = tmp_path / "raw"
    for _ in range(2):
        archive.register_raw_manifest(raw_dir, tmp_path, raw_path="raw/x.gz", source="wayback",
                                      dataset="coding_agents", source_url="u",
                                      collected_at="2026-01-01T00:00:00+00:00",
                                      provenance="historical_aa_archive", parser="parse_agents")
    assert len(archive.load_raw_manifest(raw_dir)) == 1


# --------------------------------------------------------------------------- #
# Exports
# --------------------------------------------------------------------------- #

def test_exports_contain_current_and_retired_models_with_provenance(conn, tmp_path):
    _ingest(conn, [
        {"slug": "old-model", "name": "Old Model", "intelligenceIndex": 11.0,
         "intelligenceIndexCostPerTask": 2.5, "intelligenceIndexTimePerTask": 77.0,
         "scores": json.dumps({"terminalbench-4-1": 0.4})},
    ], collected_at="2026-02-01T00:00:00+00:00", source_url="git:old", source="git_history",
        provenance=archive.PROVENANCE_HISTORICAL)
    _ingest(conn, [
        {"slug": "new-model", "name": "New Model", "intelligenceIndex": 33.0,
         "est_cost_per_task_usd": 0.5, "est_time_per_task_min": 1.0},
    ], collected_at="2026-07-01T00:00:00+00:00", source_url="test://new")
    archive.resolve_missing(conn)

    out = tmp_path / "exports"
    summary = archive.export_archive(conn, out)
    names = set(summary["exports"])
    assert {"aa_models.csv", "aa_models.json", "aa_measurements_history.csv",
            "aa_measurements_history.json.gz", "aa_benchmark_scores.csv",
            "aa_benchmark_scores.json.gz", "aa_benchmark_versions.csv",
            "aa_benchmark_versions.json", "aa_missing_data.json"} <= names

    models = list(csv.DictReader(open(out / "aa_models.csv", encoding="utf-8")))
    by_id = {r["model_id"]: r for r in models}
    assert by_id["old-model"]["status"] == "retired"
    assert by_id["old-model"]["has_measured_cost"] == "1"
    assert by_id["old-model"]["cost_per_task_usd"] == "2.5"
    assert by_id["new-model"]["status"] == "active"
    assert by_id["new-model"]["cost_type"] in ("estimated", "reconstructed")

    history = list(csv.DictReader(open(out / "aa_measurements_history.csv", encoding="utf-8")))
    assert {r["model_id"] for r in history} == {"old-model", "new-model"}
    assert any(r["provenance"] == "historical_aa_archive" for r in history)
    json_models = json.loads((out / "aa_models.json").read_text(encoding="utf-8"))
    assert json_models["counts"]["models"] == 2
    assert {m["model_id"] for m in json_models["models"]} == {"old-model", "new-model"}
    hist_json = json.loads(gzip.decompress((out / "aa_measurements_history.json.gz").read_bytes()))
    assert len(hist_json["measurements"]) == len(history)
    scores = list(csv.DictReader(open(out / "aa_benchmark_scores.csv", encoding="utf-8")))
    assert scores and all(r["comparable_group"] for r in scores)
    versions = json.loads((out / "aa_benchmark_versions.json").read_text(encoding="utf-8"))
    assert any(v["benchmark_version"] == "4.1" for v in versions["versions"])
    missing = json.loads((out / "aa_missing_data.json").read_text(encoding="utf-8"))
    assert len(missing["missing"]) >= 1


def test_latest_measured_ever_and_latest_index_any_version(conn):
    # Older version: measured cost/time and a higher index score.
    _ingest(conn, [
        {"slug": "m-flip", "name": "Flip", "intelligenceIndex": 40.0,
         "intelligenceIndexCostPerTask": 3.0, "intelligenceIndexTimePerTask": 120.0},
    ], collected_at="2026-02-01T00:00:00+00:00", source_url="git:v4")
    # Newer version (API payload): lower index score, no measured cost/time.
    payload = {
        "intelligence_index_version": "5.0.2",
        "data": [{"slug": "m-flip", "name": "Flip", "model_creator": {"name": "A"},
                  "evaluations": {"artificial_analysis_intelligence_index": 25.0}}],
    }
    content = json.dumps(payload).encode()
    snap, _ = archive.record_snapshot(
        conn, source="aa_api", dataset="api_models", source_url="test://api",
        collected_at="2026-07-01T00:00:00+00:00", content=content,
        provenance=archive.PROVENANCE_OFFICIAL_API, row_count=1, parser="aa_api",
    )
    archive.ingest_api_models(conn, payload, snap, measured_at="2026-07-01T00:00:00+00:00",
                              source_url="test://api")
    conn.commit()
    archive.resolve_missing(conn)

    out = tmp_path = Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent / "exports"
    archive.export_archive(conn, out)
    row = {r["model_id"]: r for r in csv.DictReader(open(out / "aa_models.csv", encoding="utf-8"))}["m-flip"]

    # Current-version columns stay as they are: no measured cost/time, score 25.
    assert row["intelligence_score"] == "25.0"
    assert row["cost_type"] != "measured"
    # Ever-seen measured values come from the older version, with date and version.
    assert row["latest_measured_cost_usd"] == "3.0"
    assert row["latest_measured_cost_at"] == "2026-02-01T00:00:00+00:00"
    assert row["latest_measured_cost_version"] == "artificial_analysis_intelligence_index"
    assert row["latest_measured_time_sec"] == "120.0"
    assert row["latest_measured_time_at"] == "2026-02-01T00:00:00+00:00"
    # Newest index score from any version is the lower v5.0.2 score, with its label.
    assert row["latest_index_score_any_version"] == "25.0"
    assert row["latest_index_score_version"] == "v5.0.2"
    assert row["latest_index_score_at"] == "2026-07-01T00:00:00+00:00"
