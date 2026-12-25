"""Append-only historical archive for Artificial Analysis model data.

The live pipeline overwrites ``data/*.csv`` on every run.  This module keeps a
separate, append-only history in one SQLite database
(``data/archive/aa_archive.db``) so that:

* every collected snapshot is preserved with its timestamp and raw payload;
* a model is never deleted because it left AA's live catalogue;
* measured AA values are never mixed with reconstructed estimates: every
  observation carries provenance, measurement type and methodology;
* per-benchmark scores keep their benchmark version so changed methodology
  never overwrites an earlier score.

Exports (CSV + JSON) are written by :func:`export_archive`.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import reconstruct as recon
from .logger import setup_logger

logger = setup_logger()

SCHEMA_VERSION = "1"

# Provenance classes (docs/specs/historical-archive.md).
PROVENANCE_OFFICIAL_API = "official_aa_api"
PROVENANCE_OFFICIAL_WEBSITE = "official_aa_website"
PROVENANCE_HISTORICAL = "historical_aa_archive"
PROVENANCE_RECONSTRUCTED = "reconstructed"
PROVENANCE_ESTIMATED = "estimated"
PROVENANCE_INDEPENDENT = "independent"
PROVENANCE_VALUES = (
    PROVENANCE_OFFICIAL_API,
    PROVENANCE_OFFICIAL_WEBSITE,
    PROVENANCE_HISTORICAL,
    PROVENANCE_RECONSTRUCTED,
    PROVENANCE_ESTIMATED,
    PROVENANCE_INDEPENDENT,
)

# Measurement types.
MEASURED = "measured"
RECONSTRUCTED = "reconstructed"
ESTIMATED = "estimated"
UNAVAILABLE = "unavailable"
MIXED = "mixed"

CATALOGUE_DATASETS = ("coding_agents", "agentic_models", "intelligence_index", "decision_models")

INDEX_BENCHMARK = "artificial_analysis_intelligence_index"
CODING_AGENT_BENCHMARK = "aa_coding_agent_index"
DECISION_BENCHMARK = "artificial_analysis_decision_index"

_EFFORT_TOKENS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
_MODE_TOKENS = {"non-reasoning", "thinking", "reasoning", "fast", "adaptive", "with-fallback"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    dataset TEXT NOT NULL,
    source_url TEXT,
    collected_at TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    raw_path TEXT,
    raw_ref TEXT,
    row_count INTEGER,
    parser TEXT,
    provenance TEXT NOT NULL,
    UNIQUE(dataset, content_sha256)
);
CREATE TABLE IF NOT EXISTS models (
    model_id TEXT PRIMARY KEY,
    name TEXT,
    short_name TEXT,
    creator TEXT,
    release_date TEXT,
    model_version TEXT,
    variant TEXT,
    is_reasoning INTEGER,
    is_open_weights INTEGER,
    size_class TEXT,
    first_seen TEXT,
    last_seen TEXT,
    deprecated INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
    model_id TEXT NOT NULL REFERENCES models(model_id),
    dataset TEXT NOT NULL DEFAULT '',
    display_name TEXT,
    harness TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    benchmark TEXT NOT NULL,
    benchmark_version TEXT,
    index_version TEXT,
    intelligence_score REAL,
    intelligence_scale TEXT,
    intelligence_type TEXT,
    cost_per_task_usd REAL,
    cost_type TEXT,
    time_per_task_sec REAL,
    time_type TEXT,
    input_tokens REAL,
    cached_input_tokens REAL,
    output_tokens REAL,
    reasoning_tokens REAL,
    input_price_per_1m REAL,
    output_price_per_1m REAL,
    cache_hit_price_per_1m REAL,
    output_speed_tps REAL,
    measured_at TEXT NOT NULL,
    source TEXT NOT NULL,
    source_url TEXT,
    provenance TEXT NOT NULL,
    confidence TEXT,
    measurement_type TEXT NOT NULL,
    methodology TEXT,
    raw_json TEXT,
    UNIQUE(snapshot_id, model_id, dataset, benchmark, harness, provider)
);
CREATE TABLE IF NOT EXISTS benchmark_scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
    model_id TEXT NOT NULL REFERENCES models(model_id),
    dataset TEXT NOT NULL DEFAULT '',
    benchmark TEXT NOT NULL,
    benchmark_version TEXT,
    score REAL,
    measured_at TEXT NOT NULL,
    source TEXT,
    source_url TEXT,
    provenance TEXT NOT NULL,
    UNIQUE(snapshot_id, model_id, dataset, benchmark, benchmark_version)
);
CREATE TABLE IF NOT EXISTS missing_data (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_id TEXT NOT NULL,
    metric TEXT NOT NULL,
    as_of_snapshot INTEGER,
    status TEXT NOT NULL,
    recovered_from TEXT,
    note TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(model_id, metric, as_of_snapshot)
);
CREATE INDEX IF NOT EXISTS idx_obs_model ON observations(model_id);
CREATE INDEX IF NOT EXISTS idx_obs_snapshot ON observations(snapshot_id);
CREATE INDEX IF NOT EXISTS idx_scores_model ON benchmark_scores(model_id);
CREATE INDEX IF NOT EXISTS idx_scores_benchmark ON benchmark_scores(benchmark, benchmark_version);
"""


# --------------------------------------------------------------------------- #
# Basic helpers
# --------------------------------------------------------------------------- #

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(db_path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (SCHEMA_VERSION,),
    )
    conn.commit()


def slugify(name) -> str:
    text = str(name or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text


def parse_model_identity(name=None, *, suffix=None, effort=None) -> tuple[str | None, str | None]:
    """Return ``(model_version, variant)`` parsed from a name/slug.

    ``model_version`` is the first numeric version run (``5-2`` -> ``5.2``).
    ``variant`` collects reasoning-effort / mode tokens (``xhigh``, ``max``,
    ``non-reasoning`` ...).  Both are identity aids only: the stable model id
    stays the full slug, so variants are never merged.
    """
    text = " ".join(str(p) for p in (name, suffix, effort) if p)
    slug = slugify(text)
    if not slug:
        return None, None
    tokens = slug.split("-")
    variant_tokens: list[str] = []
    if effort:
        variant_tokens.append(slugify(effort))
    if suffix:
        variant_tokens.append(slugify(suffix))
    for tok in tokens:
        if tok in _EFFORT_TOKENS or tok in _MODE_TOKENS:
            if tok not in variant_tokens:
                variant_tokens.append(tok)
    # "non-reasoning" spans two tokens; join it back when both appear adjacent.
    variant = "+".join(v for v in variant_tokens if v) or None
    if variant:
        variant = variant.replace("non+reasoning", "non-reasoning")
    version = None
    m = re.search(r"(?:^|-)(\d+(?:-\d+)*)(?=-|$)", slug)
    if m:
        version = m.group(1).replace("-", ".")
    return version, variant


def parse_benchmark_version(benchmark) -> tuple[str, str | None]:
    """Split ``terminalbench-4-1`` into family ``terminalbench`` and version ``4.1``.

    Benchmarks without a trailing version (``gpqa-diamond``) keep the full key
    as family and get ``None`` as version (unversioned).
    """
    key = str(benchmark or "")
    m = re.match(r"^(.*?)-v(\d+(?:-\d+)*)$", key)
    if m:
        return m.group(1), "v" + m.group(2).replace("-", ".")
    m = re.match(r"^(.*?)-(\d+(?:-\d+)*)$", key)
    if m:
        return m.group(1), m.group(2).replace("-", ".")
    return key, None


def _float(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return None if f != f or f in (float("inf"), float("-inf")) else f
    text = str(value).strip().replace("$", "").replace(",", "")
    if text == "" or text.lower() in {"none", "null", "nan", "n/a", "-", "\u2014"}:
        return None
    try:
        f = float(text)
    except ValueError:
        return None
    return None if f != f or f in (float("inf"), float("-inf")) else f


def _bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no"}:
        return False
    return None


def _bool_int(value):
    b = _bool(value)
    return None if b is None else int(b)


def _json_dict(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _creator_name(value):
    if value is None:
        return None
    if isinstance(value, dict):
        return value.get("name") or value.get("slug")
    text = str(value).strip()
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        return parsed.get("name") or parsed.get("slug") if isinstance(parsed, dict) else None
    return text or None


def _pick(row: dict, *keys):
    for key in keys:
        if key in row and row[key] not in (None, ""):
            return row[key]
    return None


def _deep_find(obj, keys):
    """First non-null value for any key in a nested dict/list."""
    if isinstance(obj, dict):
        for key in keys:
            if key in obj and obj[key] is not None:
                return obj[key]
        for value in obj.values():
            found = _deep_find(value, keys)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _deep_find(value, keys)
            if found is not None:
                return found
    return None


def _methodology_json(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True)


def measurement_kind(*types) -> str:
    """Collapse per-field types into one measurement_type label."""
    present = {t for t in types if t}
    if not present:
        return UNAVAILABLE
    if present == {MEASURED}:
        return MEASURED
    if len(present) == 1:
        return next(iter(present))
    return MIXED


# --------------------------------------------------------------------------- #
# Snapshots and raw payloads
# --------------------------------------------------------------------------- #

def archive_raw(raw_dir, repo_root, *, source: str, dataset: str, content: bytes,
                collected_at: str, ext: str = ".csv") -> str:
    """Gzip ``content`` into ``<raw_dir>/<source>/`` and return repo-relative path."""
    raw_dir = Path(raw_dir)
    digest = hashlib.sha256(content).hexdigest()
    target = raw_dir / source / f"{dataset}_{collected_at[:10]}_{digest[:8]}{ext}.gz"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_bytes(gzip.compress(content))
    try:
        return target.resolve().relative_to(Path(repo_root).resolve()).as_posix()
    except ValueError:
        return target.as_posix()


def register_raw_manifest(raw_dir, repo_root, *, raw_path: str, source: str, dataset: str,
                          source_url: str | None, collected_at: str, provenance: str,
                          parser: str | None) -> None:
    """Remember how to re-ingest a stored raw payload without the network.

    The manifest makes the archive DB rebuildable in CI: raw payloads stay
    committed, the SQLite file does not have to be.
    """
    raw_dir = Path(raw_dir)
    manifest = raw_dir / "manifest.jsonl"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    existing = set()
    if manifest.exists():
        for line in manifest.read_text(encoding="utf-8").splitlines():
            try:
                existing.add(json.loads(line).get("raw_path"))
            except ValueError:
                continue
    if raw_path in existing:
        return
    entry = {"raw_path": raw_path, "source": source, "dataset": dataset, "source_url": source_url,
             "collected_at": collected_at, "provenance": provenance, "parser": parser}
    with open(manifest, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


def load_raw_manifest(raw_dir) -> list[dict]:
    manifest = Path(raw_dir) / "manifest.jsonl"
    if not manifest.exists():
        return []
    entries = []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
    return entries


def record_snapshot(conn: sqlite3.Connection, *, source: str, dataset: str, source_url: str | None,
                    collected_at: str, content: bytes, provenance: str,
                    raw_path: str | None = None, raw_ref: str | None = None,
                    row_count: int | None = None, parser: str | None = None) -> tuple[int, bool]:
    """Insert a snapshot unless the same dataset+content already exists.

    Returns ``(snapshot_id, created)``.  Identical content is never stored twice
    (duplicate prevention) and an existing snapshot is never modified.
    """
    if provenance not in PROVENANCE_VALUES:
        raise ValueError(f"unknown provenance: {provenance}")
    digest = hashlib.sha256(content).hexdigest()
    # Dedupe on dataset + content only: the same payload seen through another
    # source (for example a CSV committed yesterday and replayed from git
    # history today) is the same snapshot and keeps its original source.
    row = conn.execute(
        "SELECT id FROM snapshots WHERE dataset=? AND content_sha256=?",
        (dataset, digest),
    ).fetchone()
    if row is not None:
        return int(row["id"]), False
    cur = conn.execute(
        "INSERT INTO snapshots(source, dataset, source_url, collected_at, captured_at, content_sha256,"
        " raw_path, raw_ref, row_count, parser, provenance) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (source, dataset, source_url, collected_at, utc_now(), digest, raw_path, raw_ref,
         row_count, parser, provenance),
    )
    return int(cur.lastrowid), True


def _dataset_of(conn, snapshot_id: int) -> str:
    row = conn.execute("SELECT dataset FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
    return row["dataset"] if row else ""


def snapshot_id_for(conn, *, dataset, content: bytes) -> int | None:
    row = conn.execute(
        "SELECT id FROM snapshots WHERE dataset=? AND content_sha256=?",
        (dataset, hashlib.sha256(content).hexdigest()),
    ).fetchone()
    return int(row["id"]) if row else None


# --------------------------------------------------------------------------- #
# Model catalogue (never deletes; keeps first/last seen)
# --------------------------------------------------------------------------- #

def upsert_model(conn, model_id: str, *, name=None, short_name=None, creator=None, release_date=None,
                 is_reasoning=None, is_open_weights=None, size_class=None, deprecated=None,
                 suffix=None, effort=None, measured_at=None) -> None:
    if not model_id:
        return
    version, variant = parse_model_identity(name, suffix=suffix, effort=effort)
    row = conn.execute("SELECT * FROM models WHERE model_id=?", (model_id,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO models(model_id, name, short_name, creator, release_date, model_version, variant,"
            " is_reasoning, is_open_weights, size_class, first_seen, last_seen, deprecated)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (model_id, name, short_name, creator, release_date, version, variant,
             _bool_int(is_reasoning), _bool_int(is_open_weights), size_class,
             measured_at, measured_at, 1 if deprecated is True else 0),
        )
        return
    first_seen = row["first_seen"]
    last_seen = row["last_seen"]
    if measured_at and (first_seen is None or measured_at < first_seen):
        first_seen = measured_at
    if measured_at and (last_seen is None or measured_at > last_seen):
        last_seen = measured_at

    def keep(new, old):
        return new if new not in (None, "") else old

    conn.execute(
        "UPDATE models SET name=?, short_name=?, creator=?, release_date=?, model_version=?, variant=?,"
        " is_reasoning=?, is_open_weights=?, size_class=?, first_seen=?, last_seen=?, deprecated=? WHERE model_id=?",
        (
            keep(name, row["name"]), keep(short_name, row["short_name"]), keep(creator, row["creator"]),
            keep(release_date, row["release_date"]), keep(version, row["model_version"]),
            keep(variant, row["variant"]),
            _bool_int(is_reasoning) if is_reasoning is not None else row["is_reasoning"],
            _bool_int(is_open_weights) if is_open_weights is not None else row["is_open_weights"],
            keep(size_class, row["size_class"]), first_seen, last_seen,
            1 if (deprecated is True or row["deprecated"]) else 0,
            model_id,
        ),
    )


# --------------------------------------------------------------------------- #
# Observations and benchmark scores
# --------------------------------------------------------------------------- #

def insert_observation(conn, snapshot_id: int, model_id: str, *, measured_at: str, source: str,
                       provenance: str, benchmark: str, display_name=None, harness="", provider="",
                       benchmark_version=None, index_version=None,
                       intelligence_score=None, intelligence_scale=None, intelligence_type=None,
                       cost_per_task_usd=None, cost_type=None,
                       time_per_task_sec=None, time_type=None,
                       input_tokens=None, cached_input_tokens=None, output_tokens=None,
                       reasoning_tokens=None, input_price_per_1m=None, output_price_per_1m=None,
                       cache_hit_price_per_1m=None, output_speed_tps=None,
                       source_url=None, confidence=None, methodology=None, raw=None) -> bool:
    """Insert one observation.  Duplicate key -> ignored (returns False)."""
    if provenance not in PROVENANCE_VALUES:
        raise ValueError(f"unknown provenance: {provenance}")
    dataset = _dataset_of(conn, snapshot_id)
    mtype = measurement_kind(intelligence_type, cost_type, time_type)
    values = (display_name, benchmark_version, index_version, _float(intelligence_score), intelligence_scale,
              intelligence_type, _float(cost_per_task_usd), cost_type, _float(time_per_task_sec), time_type,
              _float(input_tokens), _float(cached_input_tokens), _float(output_tokens), _float(reasoning_tokens),
              _float(input_price_per_1m), _float(output_price_per_1m), _float(cache_hit_price_per_1m),
              _float(output_speed_tps), provenance, confidence, mtype, _methodology_json(methodology))
    # Duplicate prevention: skip a row whose values equal the latest recorded
    # row for the same model/benchmark/harness/provider.  The snapshot itself
    # still keeps the timestamp and the full payload, so the value timeline is
    # complete without repeating unchanged rows on every snapshot.
    prev = conn.execute(
        "SELECT display_name, benchmark_version, index_version, intelligence_score, intelligence_scale,"
        " intelligence_type, cost_per_task_usd, cost_type, time_per_task_sec, time_type, input_tokens,"
        " cached_input_tokens, output_tokens, reasoning_tokens, input_price_per_1m, output_price_per_1m,"
        " cache_hit_price_per_1m, output_speed_tps, provenance, confidence, measurement_type, methodology"
        " FROM observations WHERE model_id=? AND dataset=? AND benchmark=? AND harness=? AND provider=?"
        " AND measured_at <= ? ORDER BY measured_at DESC, id DESC LIMIT 1",
        (model_id, dataset, benchmark, harness or "", provider or "", measured_at),
    ).fetchone()
    if prev is not None and tuple(prev) == values:
        return False
    cur = conn.execute(
        "INSERT OR IGNORE INTO observations(snapshot_id, model_id, dataset, display_name, harness, provider,"
        " benchmark, benchmark_version, index_version, intelligence_score, intelligence_scale, intelligence_type,"
        " cost_per_task_usd, cost_type, time_per_task_sec, time_type, input_tokens, cached_input_tokens,"
        " output_tokens, reasoning_tokens, input_price_per_1m, output_price_per_1m, cache_hit_price_per_1m,"
        " output_speed_tps, measured_at, source, source_url, provenance, confidence, measurement_type,"
        " methodology, raw_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (snapshot_id, model_id, dataset, display_name, harness or "", provider or "",
         benchmark, benchmark_version, index_version, _float(intelligence_score), intelligence_scale,
         intelligence_type, _float(cost_per_task_usd), cost_type, _float(time_per_task_sec), time_type,
         _float(input_tokens), _float(cached_input_tokens), _float(output_tokens), _float(reasoning_tokens),
         _float(input_price_per_1m), _float(output_price_per_1m), _float(cache_hit_price_per_1m),
         _float(output_speed_tps), measured_at, source, source_url, provenance, confidence, mtype,
         _methodology_json(methodology),
         json.dumps(raw, default=str) if raw is not None else None),
    )
    return cur.rowcount > 0


def insert_benchmark_score(conn, snapshot_id: int, model_id: str, *, benchmark: str, score,
                           measured_at: str, provenance: str, benchmark_version=None,
                           source=None, source_url=None) -> bool:
    value = _float(score)
    if value is None:
        return False
    dataset = _dataset_of(conn, snapshot_id)
    # Skip unchanged scores: a benchmark score is recorded when it first
    # appears or when it changes (including a new benchmark version).
    prev = conn.execute(
        "SELECT score FROM benchmark_scores WHERE model_id=? AND dataset=? AND benchmark=?"
        " AND COALESCE(benchmark_version,'')=? AND measured_at <= ? ORDER BY measured_at DESC, id DESC LIMIT 1",
        (model_id, dataset, benchmark, benchmark_version or "", measured_at),
    ).fetchone()
    if prev is not None and prev["score"] == value:
        return False
    cur = conn.execute(
        "INSERT OR IGNORE INTO benchmark_scores(snapshot_id, model_id, dataset, benchmark, benchmark_version,"
        " score, measured_at, source, source_url, provenance) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (snapshot_id, model_id, dataset, benchmark, benchmark_version, value, measured_at, source, source_url,
         provenance),
    )
    return cur.rowcount > 0


# --------------------------------------------------------------------------- #
# Dataset ingestors
# --------------------------------------------------------------------------- #

def _estimate_kind(row: dict) -> str:
    """Reconstructed when token-level inputs exist, otherwise a calibrated estimate."""
    tokens = row.get("canonicalEvalTokenCounts")
    if isinstance(tokens, str) and tokens.strip() not in ("", "null", "{}"):
        return RECONSTRUCTED
    if isinstance(tokens, dict) and tokens:
        return RECONSTRUCTED
    return ESTIMATED


def _estimate_methodology(row: dict, kind: str, metrics: list[str]) -> dict:
    return {
        "estimator": "intel-index estimate fields",
        "kind": kind,
        "official_aa_measurement": False,
        "metrics": metrics,
        "method": (
            "AA Intelligence Index weighted canonical token counts x list prices and output speed "
            "(intel_index_full_extract.est_metrics)"
            if kind == RECONSTRUCTED
            else "legacy pre-computed per-task estimate shipped in the intel-index CSV; "
                 "calibrated x~30 vs measured coding-agent cost and x~13 vs time (README)"
        ),
        "assumptions": [
            "weighted Intelligence Index workload, not a measured coding-agent task",
            "no prefill/TTFT, retries, caching or infra variance",
        ],
        "inputs": {k: (row.get(k) if row.get(k) not in ("", "null") else None) for k in (
            "est_cost_per_task_usd", "est_time_per_task_min", "est_time_per_task_sec",
            "price1mInputTokens", "price1mOutputTokens", "outputSpeed",
        )},
        "missing": [],
        "confidence": "low",
    }


def ingest_intel_index(conn, rows, snapshot_id: int, *, measured_at: str, source: str,
                       source_url: str | None, provenance: str) -> int:
    """Ingest rows of ``artificial_analysis_intelligence_index_full.csv``."""
    inserted = 0
    for row in rows:
        model_id = str(_pick(row, "slug") or "").strip() or slugify(_pick(row, "name", "shortName"))
        if not model_id:
            continue
        upsert_model(
            conn, model_id, name=_pick(row, "name", "shortName"), short_name=_pick(row, "shortName"),
            creator=_creator_name(_pick(row, "creator", "modelCreatorName")),
            release_date=_pick(row, "releaseDate"), is_reasoning=_pick(row, "isReasoning"),
            is_open_weights=_pick(row, "isOpenWeights"), size_class=_pick(row, "sizeClass", "paramClass"),
            deprecated=_pick(row, "deprecated"), suffix=_pick(row, "suffix"),
            effort=_pick(row, "effort", "variant"), measured_at=measured_at,
        )

        idx = _float(row.get("intelligenceIndex"))
        idx_type = None
        if idx is not None:
            idx_type = ESTIMATED if _bool(row.get("intelligenceIndexIsEstimated")) is True else MEASURED

        cost = _float(row.get("intelligenceIndexCostPerTask"))
        cost_type = MEASURED if cost is not None else None
        tsec = _float(row.get("intelligenceIndexTimePerTask"))
        time_type = MEASURED if tsec is not None else None

        est_cost = _float(row.get("est_cost_per_task_usd"))
        est_time_min = _float(row.get("est_time_per_task_min"))
        est_time_sec = _float(row.get("est_time_per_task_sec"))
        kind = _estimate_kind(row)
        estimated_metrics: list[str] = []
        if cost is None and est_cost is not None:
            cost, cost_type = est_cost, kind
            estimated_metrics.append("cost_per_task_usd")
        if tsec is None:
            if est_time_min is not None:
                tsec, time_type = est_time_min * 60.0, kind
                estimated_metrics.append("time_per_task_sec")
            elif est_time_sec is not None:
                tsec, time_type = est_time_sec, kind
                estimated_metrics.append("time_per_task_sec")
        if idx_type == ESTIMATED:
            estimated_metrics.append("intelligence_score")

        if MEASURED in (idx_type, cost_type, time_type):
            obs_provenance = provenance
        elif estimated_metrics:
            obs_provenance = RECONSTRUCTED if kind == RECONSTRUCTED else ESTIMATED
        else:
            obs_provenance = provenance
        methodology = (_estimate_methodology(row, kind, estimated_metrics)
                       if estimated_metrics else None)
        confidence = "high" if obs_provenance in (
            PROVENANCE_OFFICIAL_API, PROVENANCE_OFFICIAL_WEBSITE, PROVENANCE_HISTORICAL) else "low"

        display = _pick(row, "name", "shortName")
        ok = insert_observation(
            conn, snapshot_id, model_id, measured_at=measured_at, source=source, source_url=source_url,
            provenance=obs_provenance, benchmark=INDEX_BENCHMARK, display_name=display,
            intelligence_score=idx, intelligence_scale="0-100" if idx is not None else None,
            intelligence_type=idx_type, cost_per_task_usd=cost, cost_type=cost_type,
            time_per_task_sec=tsec, time_type=time_type,
            input_price_per_1m=_pick(row, "price1mInputTokens"),
            output_price_per_1m=_pick(row, "price1mOutputTokens"),
            cache_hit_price_per_1m=_pick(row, "cacheHitPrice"),
            output_speed_tps=_pick(row, "outputSpeed"),
            confidence=confidence, methodology=methodology, raw=None,
            # Raw rows are not duplicated per observation for the intel-index
            # dataset: each row is ~6 KB and the whole snapshot payload is kept
            # already (gzip raw file or git ref in ``snapshots``).
        )
        inserted += int(ok)

        for key, value in _json_dict(row.get("scores")).items():
            family, bver = parse_benchmark_version(key)
            insert_benchmark_score(
                conn, snapshot_id, model_id, benchmark=str(key), benchmark_version=bver, score=value,
                measured_at=measured_at, source=source, source_url=source_url, provenance=provenance,
            )
    return inserted


def ingest_coding_agents(conn, rows, snapshot_id: int, *, measured_at: str, source: str,
                         source_url: str | None, provenance: str) -> int:
    """Ingest coding-agent leaderboard rows (live CSV, API or archived page)."""
    inserted = 0
    for row in rows:
        display = str(_pick(row, "model", "model_label") or "").strip()
        harness = str(_pick(row, "harness", "agent") or "").strip()
        provider = str(_pick(row, "provider") or "").strip()
        model_id = slugify(display) or slugify(f"{harness}-{display}")
        if not model_id:
            continue
        upsert_model(
            conn, model_id, name=display, creator=_creator_name(_pick(row, "creator", "agent_creator")),
            measured_at=measured_at,
        )
        idx = _float(_pick(row, "index_score", "coding_agent_index"))
        cost = _float(_pick(row, "cost_per_task_usd", "cost_per_task"))
        tsec = _float(_pick(row, "avg_execution_time_sec", "time_per_task_seconds"))
        inp = _float(_pick(row, "input_tokens", "input_tokens_per_task"))
        out = _float(_pick(row, "output_tokens", "output_tokens_per_task"))
        cached = _float(_pick(row, "cached_input_tokens", "cache_read_tokens_per_task"))
        cache_rate = _float(row.get("cache_hit_rate"))
        if cached is None and inp is not None and cache_rate is not None:
            cached = inp * cache_rate
        ok = insert_observation(
            conn, snapshot_id, model_id, measured_at=measured_at, source=source, source_url=source_url,
            provenance=provenance, benchmark=CODING_AGENT_BENCHMARK, display_name=display,
            harness=harness, provider=provider,
            intelligence_score=idx, intelligence_scale="0-1" if idx is not None else None,
            intelligence_type=MEASURED if idx is not None else None,
            cost_per_task_usd=cost, cost_type=MEASURED if cost is not None else None,
            time_per_task_sec=tsec, time_type=MEASURED if tsec is not None else None,
            input_tokens=inp, cached_input_tokens=cached, output_tokens=out,
            confidence="high", raw=row,
        )
        inserted += int(ok)
        for key, value in _json_dict(row.get("scores")).items():
            _, bver = parse_benchmark_version(key)
            insert_benchmark_score(
                conn, snapshot_id, model_id, benchmark=str(key), benchmark_version=bver, score=value,
                measured_at=measured_at, source=source, source_url=source_url, provenance=provenance,
            )
    return inserted


def _match_intel_row(intel_lookup: dict | None, model_id: str, cost, tsec):
    if not intel_lookup:
        return None, None
    row = intel_lookup.get(model_id)
    if not row:
        return None, None
    measured_cost = _float(row.get("intelligenceIndexCostPerTask"))
    measured_time = _float(row.get("intelligenceIndexTimePerTask"))
    est_cost = _float(row.get("est_cost_per_task_usd"))
    est_time = _float(row.get("est_time_per_task_min"))
    by_cost = cost is not None and measured_cost is not None and abs(cost - measured_cost) < 0.01
    by_time = tsec is not None and measured_time is not None and abs(tsec - measured_time) < 0.5
    if by_cost or by_time:
        return MEASURED, MEASURED
    from_est = ((cost is not None and est_cost is not None and abs(cost - est_cost) < 0.01)
                or (tsec is not None and est_time is not None and abs(tsec - est_time * 60.0) < 1.0))
    if from_est:
        kind = _estimate_kind(row)
        return kind, kind
    return None, None


def ingest_model_rows(conn, rows, snapshot_id: int, *, measured_at: str, source: str,
                      source_url: str | None, provenance: str, intel_lookup: dict | None = None) -> int:
    """Ingest per-model capability rows (live agentic CSV, API detail or archived page).

    Measured values come from ``costPerTask`` / ``timePerTaskSeconds`` or the
    intel-index measured fields.  When the caller merges the intel-index
    ``est_*`` fallback into a row (``intel_lookup`` supplied), matching values
    are labelled reconstructed/estimated instead of measured.
    """
    inserted = 0
    for row in rows:
        model_id = (str(_pick(row, "slug") or "").strip()
                    or slugify(_pick(row, "model", "name", "short_name")))
        if not model_id:
            continue
        upsert_model(
            conn, model_id, name=_pick(row, "model", "name", "short_name"),
            short_name=_pick(row, "short_name", "shortName"),
            creator=_creator_name(_pick(row, "creator", "model_creator")),
            release_date=_pick(row, "release_date", "releaseDate"),
            is_reasoning=_pick(row, "is_reasoning", "isReasoning"),
            is_open_weights=_pick(row, "is_open_weights", "isOpenWeights"),
            size_class=_pick(row, "size_class", "sizeClass", "paramClass"),
            deprecated=_pick(row, "deprecated"), suffix=_pick(row, "suffix"),
            effort=_pick(row, "effort"), measured_at=measured_at,
        )
        idx = _float(_pick(row, "intelligence_index", "intelligenceIndex"))
        idx_type = None
        if idx is not None:
            idx_type = ESTIMATED if _bool(_pick(row, "intelligence_index_is_estimated",
                                                "intelligenceIndexIsEstimated")) is True else MEASURED
        cost = _float(_pick(row, "cost_per_task_usd", "intelligenceIndexCostPerTask"))
        tsec = _float(_pick(row, "avg_execution_time_sec", "intelligenceIndexTimePerTask"))
        cost_type = MEASURED if cost is not None else None
        time_type = MEASURED if tsec is not None else None
        estimated_metrics = []
        matched_cost, matched_time = _match_intel_row(intel_lookup, model_id, cost, tsec)
        if matched_cost in (RECONSTRUCTED, ESTIMATED):
            cost_type = matched_cost
            estimated_metrics.append("cost_per_task_usd")
        if matched_time in (RECONSTRUCTED, ESTIMATED):
            time_type = matched_time
            estimated_metrics.append("time_per_task_sec")

        if MEASURED in (idx_type, cost_type, time_type):
            obs_provenance = provenance
        elif estimated_metrics:
            kind = RECONSTRUCTED if RECONSTRUCTED in (cost_type, time_type) else ESTIMATED
            obs_provenance = kind
        else:
            obs_provenance = provenance
        methodology = None
        if estimated_metrics:
            kind = RECONSTRUCTED if RECONSTRUCTED in (cost_type, time_type) else ESTIMATED
            kit_row = (intel_lookup or {}).get(model_id) or row
            methodology = _estimate_methodology(kit_row, kind, estimated_metrics)
        confidence = "high" if obs_provenance in (
            PROVENANCE_OFFICIAL_API, PROVENANCE_OFFICIAL_WEBSITE, PROVENANCE_HISTORICAL) else "low"

        ok = insert_observation(
            conn, snapshot_id, model_id, measured_at=measured_at, source=source, source_url=source_url,
            provenance=obs_provenance, benchmark=INDEX_BENCHMARK,
            display_name=_pick(row, "model", "name", "short_name"),
            intelligence_score=idx, intelligence_scale="0-100" if idx is not None else None,
            intelligence_type=idx_type, cost_per_task_usd=cost, cost_type=cost_type,
            time_per_task_sec=tsec, time_type=time_type,
            output_tokens=_pick(row, "output_tokens"),
            reasoning_tokens=_pick(row, "reasoning_tokens"),
            input_price_per_1m=_pick(row, "input_price_per_1m", "price1mInputTokens"),
            output_price_per_1m=_pick(row, "output_price_per_1m", "price1mOutputTokens"),
            cache_hit_price_per_1m=_pick(row, "cache_hit_price_per_1m", "cacheHitPrice"),
            output_speed_tps=_pick(row, "output_speed_tps", "outputSpeed"),
            confidence=confidence, methodology=methodology, raw=row,
        )
        inserted += int(ok)
        for key, value in _json_dict(_pick(row, "scores")).items():
            _, bver = parse_benchmark_version(key)
            insert_benchmark_score(
                conn, snapshot_id, model_id, benchmark=str(key), benchmark_version=bver, score=value,
                measured_at=measured_at, source=source, source_url=source_url, provenance=provenance,
            )
    return inserted


def ingest_decision_models(conn, rows, snapshot_id: int, *, measured_at: str, source: str,
                           source_url: str | None, provenance: str, benchmark_version=None) -> int:
    inserted = 0
    for row in rows:
        name = _pick(row, "name", "model_name", "model")
        host = _pick(row, "host_name", "host")
        model_id = (str(_pick(row, "model_slug") or "").strip()
                    or slugify(name) or slugify(f"{host}-{name}"))
        if not model_id:
            continue
        upsert_model(conn, model_id, name=name, creator=_creator_name(_pick(row, "model_creator", "creator")),
                     measured_at=measured_at)
        idx = _float(_pick(row, "decision_index"))
        cost = _float(_pick(row, "cost_per_task", "cost_per_task_usd"))
        tsec = _float(_pick(row, "time_per_task_seconds", "avg_execution_time_sec"))
        ok = insert_observation(
            conn, snapshot_id, model_id, measured_at=measured_at, source=source, source_url=source_url,
            provenance=provenance, benchmark=DECISION_BENCHMARK, benchmark_version=benchmark_version,
            display_name=name, harness=str(host or ""), provider=str(_pick(row, "contestant_kind") or ""),
            intelligence_score=idx, intelligence_scale="0-100" if idx is not None else None,
            intelligence_type=MEASURED if idx is not None else None,
            cost_per_task_usd=cost, cost_type=MEASURED if cost is not None else None,
            time_per_task_sec=tsec, time_type=MEASURED if tsec is not None else None,
            confidence="high", raw=row,
        )
        inserted += int(ok)
    return inserted


# --------------------------------------------------------------------------- #
# Official AA Data API v2 ingestion
# --------------------------------------------------------------------------- #

def _api_speed(perf) -> float | None:
    return _float(_deep_find(perf, [
        "median_output_tokens_per_second", "mean_output_tokens_per_second", "output_tokens_per_second",
    ]))


def _api_time_per_task(item) -> float | None:
    return _float(_deep_find(item, ["time_per_task_seconds", "median_time_per_task_seconds"]))


def _api_cost_per_task(item) -> float | None:
    node = item.get("artificial_analysis_intelligence_index_cost")
    if isinstance(node, dict):
        return _float(_deep_find(node, ["cost_per_task_usd", "cost_per_task", "mean_cost_per_task_usd"]))
    return None


def ingest_api_models(conn, payload: dict, snapshot_id: int, *, measured_at: str, source_url: str | None,
                      provenance: str = PROVENANCE_OFFICIAL_API) -> int:
    """Ingest ``/api/v2/language/models`` or ``/language/models/free`` payloads."""
    version = payload.get("intelligence_index_version")
    index_version = f"v{version}" if version is not None else None
    inserted = 0
    for item in payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("slug") or "").strip() or slugify(item.get("name"))
        if not model_id:
            continue
        upsert_model(
            conn, model_id, name=item.get("name"), creator=_creator_name(item.get("model_creator")),
            release_date=item.get("release_date"), is_reasoning=item.get("reasoning_model"),
            measured_at=measured_at,
        )
        evaluations = item.get("evaluations") if isinstance(item.get("evaluations"), dict) else {}
        idx = _float(evaluations.get("artificial_analysis_intelligence_index"))
        pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
        perf = item.get("performance_v3") if isinstance(item.get("performance_v3"), dict) else {}
        tokens = item.get("artificial_analysis_intelligence_index_token_counts")
        tokens = tokens if isinstance(tokens, dict) else {}
        cost = _api_cost_per_task(item)
        tsec = _api_time_per_task(item)
        ok = insert_observation(
            conn, snapshot_id, model_id, measured_at=measured_at, source="aa_api", source_url=source_url,
            provenance=provenance, benchmark=INDEX_BENCHMARK, benchmark_version=index_version,
            index_version=index_version, display_name=item.get("name"),
            intelligence_score=idx, intelligence_scale="0-100" if idx is not None else None,
            intelligence_type=MEASURED if idx is not None else None,
            cost_per_task_usd=cost, cost_type=MEASURED if cost is not None else None,
            time_per_task_sec=tsec, time_type=MEASURED if tsec is not None else None,
            input_tokens=_float(_deep_find(tokens, ["input", "input_tokens", "total_input_tokens"])),
            cached_input_tokens=_float(_deep_find(tokens, ["cached_input", "cached_input_tokens", "cache_read"])),
            output_tokens=_float(_deep_find(tokens, ["output", "output_tokens", "total_output_tokens"])),
            reasoning_tokens=_float(_deep_find(tokens, ["reasoning", "reasoning_tokens"])),
            input_price_per_1m=_float(pricing.get("price_1m_input_tokens")),
            output_price_per_1m=_float(pricing.get("price_1m_output_tokens")),
            cache_hit_price_per_1m=_float(pricing.get("price_1m_cache_hit_tokens")),
            output_speed_tps=_api_speed(perf),
            confidence="high", raw=item,
        )
        inserted += int(ok)
        for key, value in evaluations.items():
            if key == "artificial_analysis_intelligence_index":
                continue
            val = _float(value)
            if val is None:
                continue
            _, bver = parse_benchmark_version(key)
            if bver is None and key.startswith("artificial_analysis_"):
                bver = index_version
            insert_benchmark_score(
                conn, snapshot_id, model_id, benchmark=str(key), benchmark_version=bver, score=val,
                measured_at=measured_at, source="aa_api", source_url=source_url, provenance=provenance,
            )
    return inserted


def ingest_api_coding_agents(conn, payload: dict, snapshot_id: int, *, measured_at: str,
                             source_url: str | None, provenance: str = PROVENANCE_OFFICIAL_API) -> int:
    version = payload.get("coding_agent_index_version")
    index_version = str(version) if version is not None else None
    inserted = 0
    for item in payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        model_field = item.get("model")
        if isinstance(model_field, dict):
            model_text = model_field.get("slug") or model_field.get("name")
            display = model_field.get("name") or model_field.get("slug")
        else:
            model_text = item.get("model") or item.get("model_label")
            display = item.get("model_label") or model_text
        if not model_text and item.get("model_label"):
            model_text = item.get("model_label")
        model_id = slugify(model_text)
        if not model_id:
            continue
        harness = item.get("agent")
        if isinstance(harness, dict):
            harness = harness.get("name") or harness.get("slug")
        upsert_model(conn, model_id, name=display, creator=_creator_name(item.get("model_creators")),
                     measured_at=measured_at)
        idx = _float(item.get("coding_agent_index"))
        cost = _float(item.get("cost_per_task"))
        tsec = _float(item.get("time_per_task_seconds"))
        ok = insert_observation(
            conn, snapshot_id, model_id, measured_at=measured_at, source="aa_api", source_url=source_url,
            provenance=provenance, benchmark=CODING_AGENT_BENCHMARK, benchmark_version=index_version,
            index_version=index_version, display_name=display, harness=str(harness or ""),
            provider=str(item.get("provider") or ""),
            intelligence_score=idx, intelligence_scale="0-100" if idx is not None else None,
            intelligence_type=MEASURED if idx is not None else None,
            cost_per_task_usd=cost, cost_type=MEASURED if cost is not None else None,
            time_per_task_sec=tsec, time_type=MEASURED if tsec is not None else None,
            input_tokens=_float(item.get("input_tokens_per_task")),
            cached_input_tokens=_float(item.get("cache_read_tokens_per_task")),
            output_tokens=_float(item.get("output_tokens_per_task")),
            confidence="high", raw=item,
        )
        inserted += int(ok)
        for ev in item.get("evaluations") or []:
            if not isinstance(ev, dict):
                continue
            slug = ev.get("slug") or ev.get("name")
            score = _float(ev.get("score"))
            if not slug or score is None:
                continue
            # API scores are 0-100; AA website per-benchmark scores are 0-1.  Keep
            # the published value and record the scale in the benchmark key.
            _, bver = parse_benchmark_version(slug)
            if bver is None:
                _, bver = parse_benchmark_version(slugify(ev.get("name") or ""))
            insert_benchmark_score(
                conn, snapshot_id, model_id, benchmark=str(slug), benchmark_version=bver, score=score,
                measured_at=measured_at, source="aa_api", source_url=source_url, provenance=provenance,
            )
    return inserted


def ingest_api_decision(conn, payload: dict, snapshot_id: int, *, measured_at: str,
                        source_url: str | None, provenance: str = PROVENANCE_OFFICIAL_API) -> int:
    version = payload.get("decision_index_version")
    return ingest_decision_models(
        conn, payload.get("data") or [], snapshot_id, measured_at=measured_at, source="aa_api",
        source_url=source_url, provenance=provenance, benchmark_version=str(version) if version else None,
    )


# --------------------------------------------------------------------------- #
# Missing-data recovery and reconstruction
# --------------------------------------------------------------------------- #

def _latest_catalogue_snapshot(conn):
    return conn.execute(
        "SELECT * FROM snapshots WHERE dataset != 'reconstruction' ORDER BY collected_at DESC, id DESC LIMIT 1"
    ).fetchone()


def _observation_dict(row) -> dict:
    return {k: row[k] for k in row.keys()}


def resolve_missing(conn, *, reconstruct: bool = True) -> dict:
    """Identify models with missing measured cost/time and try recovery.

    Order: local archive history -> priced/token inputs in the latest
    observation (reconstruction) -> explicit ``unavailable``.  API/website/
    archive collection feeds the archive first, so this function only reads
    from it.  Results land in ``missing_data``.
    """
    latest_snap = _latest_catalogue_snapshot(conn)
    if latest_snap is None:
        return {"checked": 0, "recovered": 0, "reconstructed": 0, "unavailable": 0}
    as_of = int(latest_snap["id"])

    obs_rows = conn.execute(
        "SELECT o.*, s.dataset AS snap_dataset FROM observations o JOIN snapshots s ON s.id = o.snapshot_id"
        " WHERE s.dataset != 'reconstruction' ORDER BY o.measured_at, o.id"
    ).fetchall()
    latest_at = latest_snap["collected_at"]
    catalogue_ids = {
        r["model_id"] for r in conn.execute(
            "SELECT model_id FROM models WHERE last_seen=?", (latest_at,))
    }
    if not catalogue_ids:
        catalogue_ids = {
            r["model_id"] for r in conn.execute(
                "SELECT DISTINCT model_id FROM observations WHERE snapshot_id=?", (as_of,))
        }

    history: dict[tuple[str, str], list] = {}
    latest_obs: dict[str, object] = {}
    for r in obs_rows:
        history.setdefault((r["model_id"], "cost_per_task_usd"), []).append(r)
        history.setdefault((r["model_id"], "time_per_task_sec"), []).append(r)
        latest_obs[r["model_id"]] = r

    conn.execute("DELETE FROM missing_data WHERE as_of_snapshot=?", (as_of,))
    counts = {"checked": 0, "recovered": 0, "reconstructed": 0, "unavailable": 0}
    now = utc_now()
    for model_id in sorted(catalogue_ids):
        obs = latest_obs.get(model_id)
        if obs is None:
            continue
        for metric, value_key, type_key in (
            ("cost_per_task_usd", "cost_per_task_usd", "cost_type"),
            ("time_per_task_sec", "time_per_task_sec", "time_type"),
        ):
            counts["checked"] += 1
            if obs[value_key] is not None and obs[type_key] == MEASURED:
                continue
            prior = [r for r in history.get((model_id, metric), []) if r[value_key] is not None]
            measured_prior = [r for r in prior if r[type_key] == MEASURED]
            if measured_prior:
                src = measured_prior[-1]
                counts["recovered"] += 1
                _upsert_missing(conn, model_id, metric, as_of, "recovered",
                                f"snapshot {src['snapshot_id']} at {src['measured_at']} ({src['source']})",
                                "measured value exists in archive history but not in the latest catalogue; "
                                "see observations history", now)
                continue
            if obs[value_key] is not None and obs[type_key] in (RECONSTRUCTED, ESTIMATED):
                counts["reconstructed"] += 1
                _upsert_missing(conn, model_id, metric, as_of, obs[type_key],
                                f"snapshot {obs['snapshot_id']} at {obs['measured_at']}",
                                "value in latest observation is not measured; see methodology", now)
                continue
            est_prior = [r for r in prior if r[type_key] in (RECONSTRUCTED, ESTIMATED)]
            if est_prior:
                counts["reconstructed"] += 1
                src = est_prior[-1]
                _upsert_missing(conn, model_id, metric, as_of, src[type_key],
                                f"snapshot {src['snapshot_id']} at {src['measured_at']}",
                                "non-measured value exists in archive history only", now)
                continue
            recon_result = None
            if reconstruct:
                inputs = _observation_dict(obs)
                if metric == "cost_per_task_usd":
                    recon_result = recon.reconstruct_cost_per_task(
                        input_tokens=inputs.get("input_tokens"),
                        cached_input_tokens=inputs.get("cached_input_tokens"),
                        output_tokens=inputs.get("output_tokens"),
                        reasoning_tokens=inputs.get("reasoning_tokens"),
                        input_price_per_1m=inputs.get("input_price_per_1m"),
                        output_price_per_1m=inputs.get("output_price_per_1m"),
                        cache_hit_price_per_1m=inputs.get("cache_hit_price_per_1m"),
                    )
                else:
                    recon_result = recon.reconstruct_time_per_task(
                        output_tokens=inputs.get("output_tokens"),
                        reasoning_tokens=inputs.get("reasoning_tokens"),
                        output_tokens_per_second=inputs.get("output_speed_tps"),
                    )
            if recon_result and recon_result["value"] is not None:
                snap_id, _ = record_snapshot(
                    conn, source="reconstruction", dataset="reconstruction",
                    source_url=obs["source_url"], collected_at=obs["measured_at"],
                    content=json.dumps(recon_result["methodology"], sort_keys=True).encode(),
                    provenance=PROVENANCE_RECONSTRUCTED, row_count=1, parser="reconstruct",
                )
                if metric == "cost_per_task_usd":
                    insert_observation(
                        conn, snap_id, model_id, measured_at=obs["measured_at"],
                        source="reconstruction", source_url=obs["source_url"],
                        provenance=PROVENANCE_RECONSTRUCTED, benchmark=obs["benchmark"],
                        harness=obs["harness"], provider=obs["provider"],
                        display_name=obs["display_name"], cost_per_task_usd=recon_result["value"],
                        cost_type=RECONSTRUCTED, confidence="low",
                        methodology=recon_result["methodology"],
                    )
                else:
                    insert_observation(
                        conn, snap_id, model_id, measured_at=obs["measured_at"],
                        source="reconstruction", source_url=obs["source_url"],
                        provenance=PROVENANCE_RECONSTRUCTED, benchmark=obs["benchmark"],
                        harness=obs["harness"], provider=obs["provider"],
                        display_name=obs["display_name"], time_per_task_sec=recon_result["value"],
                        time_type=RECONSTRUCTED, confidence="low",
                        methodology=recon_result["methodology"],
                    )
                counts["reconstructed"] += 1
                _upsert_missing(conn, model_id, metric, as_of, "reconstructed",
                                f"reconstruction from snapshot {obs['snapshot_id']} inputs",
                                "reconstructed from tokens x list prices or tokens / speed; "
                                "not an AA measurement", now)
                continue
            missing_inputs = recon.missing_inputs_for(metric, _observation_dict(obs))
            counts["unavailable"] += 1
            _upsert_missing(conn, model_id, metric, as_of, "unavailable", None,
                            "no measured history and insufficient inputs to reconstruct: missing "
                            + ", ".join(missing_inputs), now)
    conn.commit()
    return counts


def _upsert_missing(conn, model_id, metric, as_of, status, recovered_from, note, now):
    conn.execute(
        "INSERT INTO missing_data(model_id, metric, as_of_snapshot, status, recovered_from, note, updated_at)"
        " VALUES (?,?,?,?,?,?,?)"
        " ON CONFLICT(model_id, metric, as_of_snapshot) DO UPDATE SET status=excluded.status,"
        " recovered_from=excluded.recovered_from, note=excluded.note, updated_at=excluded.updated_at",
        (model_id, metric, as_of, status, recovered_from, note, now),
    )


# --------------------------------------------------------------------------- #
# Exports
# --------------------------------------------------------------------------- #

def _write_csv(path: Path, rows: list[dict], columns: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in columns})


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")


def _write_json_gz(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"), 9))


MODEL_COLUMNS = [
    "model_id", "model_name", "short_name", "creator", "release_date", "model_version", "variant",
    "status", "deprecated", "first_seen", "last_seen", "last_confirmed_at", "snapshots_seen", "latest_measured_at",
    "latest_source", "latest_provenance", "latest_benchmark", "latest_index_version",
    "intelligence_score", "intelligence_scale", "intelligence_type",
    "cost_per_task_usd", "cost_type", "time_per_task_sec", "time_type",
    "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens",
    "input_price_per_1m", "output_price_per_1m", "cache_hit_price_per_1m", "output_speed_tps",
    "has_measured_cost", "has_measured_time", "has_reconstructed_cost", "has_reconstructed_time",
    "cost_source", "time_source", "missing_fields",
    "latest_measured_cost_usd", "latest_measured_cost_at", "latest_measured_cost_version",
    "latest_measured_time_sec", "latest_measured_time_at", "latest_measured_time_version",
    "latest_index_score_any_version", "latest_index_score_version", "latest_index_score_at",
]

MEASUREMENT_COLUMNS = [
    "snapshot_id", "dataset", "source", "source_url", "raw_path", "raw_ref",
    "model_id", "display_name", "harness", "provider", "benchmark", "benchmark_version", "index_version",
    "intelligence_score", "intelligence_scale", "intelligence_type",
    "cost_per_task_usd", "cost_type", "time_per_task_sec", "time_type",
    "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens",
    "input_price_per_1m", "output_price_per_1m", "cache_hit_price_per_1m", "output_speed_tps",
    "measured_at", "provenance", "confidence", "measurement_type", "methodology",
]

SCORE_COLUMNS = [
    "benchmark", "benchmark_family", "benchmark_version", "model_id", "score",
    "measured_at", "snapshot_id", "source", "provenance", "comparable_group",
]

VERSION_COLUMNS = [
    "benchmark_family", "benchmark", "benchmark_version", "observations", "models",
    "first_seen", "last_seen", "other_versions_in_family", "directly_comparable", "comparability_note",
]


def build_model_rows(conn) -> list[dict]:
    """One row per model (current + retired) with its latest values and gaps."""
    latest_snap = _latest_catalogue_snapshot(conn)
    latest_at = latest_snap["collected_at"] if latest_snap else None
    models = conn.execute("SELECT * FROM models ORDER BY model_id").fetchall()
    obs = conn.execute(
        "SELECT o.*, s.dataset AS snap_dataset, s.source AS snap_source, s.raw_path AS snap_raw_path,"
        " s.raw_ref AS snap_raw_ref FROM observations o JOIN snapshots s ON s.id = o.snapshot_id"
        " ORDER BY o.measured_at, o.id"
    ).fetchall()
    by_model: dict[str, list] = {}
    for row in obs:
        by_model.setdefault(row["model_id"], []).append(row)

    rows: list[dict] = []
    for m in models:
        history = by_model.get(m["model_id"], [])
        catalogue = [r for r in history if r["snap_dataset"] != "reconstruction"]
        latest = catalogue[-1] if catalogue else None
        reconstructed = [r for r in history if r["snap_dataset"] == "reconstruction"]

        def fallback(value_col, type_col):
            if latest is not None and latest[value_col] is not None:
                return latest[value_col], latest[type_col], "archive"
            for r in reconstructed:
                if r[value_col] is None:
                    continue
                return r[value_col], r[type_col], "reconstruction"
            return None, None, UNAVAILABLE

        cost_val, cost_type, cost_source = fallback("cost_per_task_usd", "cost_type")
        time_val, time_type, time_source = fallback("time_per_task_sec", "time_type")

        def latest_measured(value_col, type_col):
            """Newest measured value ever stored for this model, even from an older version."""
            for r in reversed(catalogue):
                if r[type_col] == MEASURED and r[value_col] is not None:
                    version = r["index_version"] or r["benchmark_version"] or r["benchmark"]
                    return r[value_col], r["measured_at"], version
            return None, None, None

        def latest_index_score():
            """Newest recorded Intelligence Index score from any index version."""
            for r in reversed(catalogue):
                if r["intelligence_score"] is not None:
                    version = r["index_version"] or r["benchmark_version"] or r["benchmark"]
                    return r["intelligence_score"], r["measured_at"], version
            return None, None, None

        ever_cost, ever_cost_at, ever_cost_version = latest_measured("cost_per_task_usd", "cost_type")
        ever_time, ever_time_at, ever_time_version = latest_measured("time_per_task_sec", "time_type")
        any_score, any_score_at, any_score_version = latest_index_score()

        has_measured_cost = any(r["cost_type"] == MEASURED and r["cost_per_task_usd"] is not None for r in history)
        has_measured_time = any(r["time_type"] == MEASURED and r["time_per_task_sec"] is not None for r in history)
        status = "active" if (m["last_seen"] == latest_at and latest_at is not None) else "retired"
        if m["deprecated"]:
            status = "retired"
        missing = []
        if cost_val is None:
            missing.append("cost_per_task_usd")
        elif cost_type != MEASURED:
            missing.append("measured_cost_per_task_usd")
        if time_val is None:
            missing.append("time_per_task_sec")
        elif time_type != MEASURED:
            missing.append("measured_time_per_task_sec")
        if latest is None or latest["intelligence_score"] is None:
            missing.append("intelligence_score")
        if latest is None or latest["input_price_per_1m"] is None:
            missing.append("input_price_per_1m")
        if latest is None or latest["output_speed_tps"] is None:
            missing.append("output_speed_tps")

        rows.append({
            "model_id": m["model_id"],
            "model_name": (latest["display_name"] if latest and latest["display_name"] else m["name"]),
            "short_name": m["short_name"],
            "creator": m["creator"],
            "release_date": m["release_date"],
            "model_version": m["model_version"],
            "variant": m["variant"],
            "status": status,
            "deprecated": m["deprecated"],
            "first_seen": m["first_seen"],
            "last_seen": m["last_seen"],
            "last_confirmed_at": m["last_seen"],
            "snapshots_seen": len({r["snapshot_id"] for r in catalogue}),
            "latest_measured_at": latest["measured_at"] if latest else None,
            "latest_source": latest["source"] if latest else None,
            "latest_provenance": latest["provenance"] if latest else None,
            "latest_benchmark": latest["benchmark"] if latest else None,
            "latest_index_version": latest["index_version"] if latest else None,
            "intelligence_score": latest["intelligence_score"] if latest else None,
            "intelligence_scale": latest["intelligence_scale"] if latest else None,
            "intelligence_type": latest["intelligence_type"] if latest else None,
            "cost_per_task_usd": cost_val,
            "cost_type": cost_type,
            "time_per_task_sec": time_val,
            "time_type": time_type,
            "input_tokens": latest["input_tokens"] if latest else None,
            "cached_input_tokens": latest["cached_input_tokens"] if latest else None,
            "output_tokens": latest["output_tokens"] if latest else None,
            "reasoning_tokens": latest["reasoning_tokens"] if latest else None,
            "input_price_per_1m": latest["input_price_per_1m"] if latest else None,
            "output_price_per_1m": latest["output_price_per_1m"] if latest else None,
            "cache_hit_price_per_1m": latest["cache_hit_price_per_1m"] if latest else None,
            "output_speed_tps": latest["output_speed_tps"] if latest else None,
            "has_measured_cost": int(has_measured_cost),
            "has_measured_time": int(has_measured_time),
            "has_reconstructed_cost": int(any(r["cost_type"] == RECONSTRUCTED for r in history)),
            "has_reconstructed_time": int(any(r["time_type"] == RECONSTRUCTED for r in history)),
            "cost_source": cost_source,
            "time_source": time_source,
            "missing_fields": ";".join(missing),
            "latest_measured_cost_usd": ever_cost,
            "latest_measured_cost_at": ever_cost_at,
            "latest_measured_cost_version": ever_cost_version,
            "latest_measured_time_sec": ever_time,
            "latest_measured_time_at": ever_time_at,
            "latest_measured_time_version": ever_time_version,
            "latest_index_score_any_version": any_score,
            "latest_index_score_version": any_score_version,
            "latest_index_score_at": any_score_at,
        })
    return rows


def build_measurement_rows(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT o.*, s.raw_path AS raw_path, s.raw_ref AS raw_ref FROM observations o"
        " JOIN snapshots s ON s.id = o.snapshot_id ORDER BY o.measured_at, o.id"
    ).fetchall()
    return [{k: r[k] for k in MEASUREMENT_COLUMNS} for r in rows]


def build_score_rows(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM benchmark_scores ORDER BY benchmark, benchmark_version, measured_at, model_id"
    ).fetchall()
    out = []
    for r in rows:
        family, _ = parse_benchmark_version(r["benchmark"])
        version = r["benchmark_version"] or "unversioned"
        out.append({
            "benchmark": r["benchmark"],
            "benchmark_family": family,
            "benchmark_version": version,
            "model_id": r["model_id"],
            "score": r["score"],
            "measured_at": r["measured_at"],
            "snapshot_id": r["snapshot_id"],
            "source": r["source"],
            "provenance": r["provenance"],
            "comparable_group": f"{family}@{version}",
        })
    return out


def build_version_rows(conn) -> list[dict]:
    """Summarise benchmark versions and state comparability explicitly."""
    grouped: dict[tuple[str, str], dict] = {}
    for r in conn.execute(
        "SELECT benchmark, benchmark_version, score, measured_at, model_id FROM benchmark_scores"
    ):
        family, parsed_version = parse_benchmark_version(r["benchmark"])
        version = r["benchmark_version"] or "unversioned"
        if r["benchmark_version"] is None and parsed_version is None:
            version = "unversioned"
        key = (r["benchmark"], version)
        entry = grouped.setdefault(key, {
            "benchmark": r["benchmark"], "benchmark_family": family, "benchmark_version": version,
            "observations": 0, "models": set(), "first_seen": r["measured_at"], "last_seen": r["measured_at"],
        })
        entry["observations"] += 1
        entry["models"].add(r["model_id"])
        entry["first_seen"] = min(entry["first_seen"], r["measured_at"])
        entry["last_seen"] = max(entry["last_seen"], r["measured_at"])
    # Index versions recorded on observations (API carries index_version).
    for r in conn.execute(
        "SELECT benchmark, COALESCE(index_version, benchmark_version) AS version, model_id, measured_at,"
        " intelligence_score FROM observations WHERE intelligence_score IS NOT NULL"
    ):
        version = r["version"] or "unversioned"
        key = (r["benchmark"], version)
        entry = grouped.setdefault(key, {
            "benchmark": r["benchmark"], "benchmark_family": parse_benchmark_version(r["benchmark"])[0],
            "benchmark_version": version, "observations": 0, "models": set(),
            "first_seen": r["measured_at"], "last_seen": r["measured_at"],
        })
        entry["observations"] += 1
        entry["models"].add(r["model_id"])
        entry["first_seen"] = min(entry["first_seen"], r["measured_at"])
        entry["last_seen"] = max(entry["last_seen"], r["measured_at"])

    versions_by_family: dict[str, set] = {}
    for (_, version), entry in grouped.items():
        versions_by_family.setdefault(entry["benchmark_family"], set()).add(version)
    out = []
    for (benchmark, version), entry in sorted(grouped.items()):
        family = entry["benchmark_family"]
        others = sorted(v for v in versions_by_family.get(family, set()) if v != version)
        multi = bool(others)
        out.append({
            "benchmark": benchmark,
            "benchmark_family": family,
            "benchmark_version": version,
            "observations": entry["observations"],
            "models": len(entry["models"]),
            "first_seen": entry["first_seen"],
            "last_seen": entry["last_seen"],
            "other_versions_in_family": ";".join(others),
            "directly_comparable": "same_version_only" if multi else "single_version_observed",
            "comparability_note": (
                f"scores are NOT directly comparable with versions {', '.join(others)} of {family}"
                if multi
                else "only one version observed so far"
            ),
        })
    return out


def export_archive(conn, out_dir) -> dict:
    """Write unified CSV + JSON exports (current and retired models)."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    generated_at = utc_now()

    models = build_model_rows(conn)
    measurements = build_measurement_rows(conn)
    scores = build_score_rows(conn)
    versions = build_version_rows(conn)
    missing = [dict(r) for r in conn.execute("SELECT * FROM missing_data ORDER BY model_id, metric")]

    _write_csv(out / "aa_models.csv", models, MODEL_COLUMNS)
    _write_csv(out / "aa_measurements_history.csv", measurements, MEASUREMENT_COLUMNS)
    _write_csv(out / "aa_benchmark_scores.csv", scores, SCORE_COLUMNS)
    _write_csv(out / "aa_benchmark_versions.csv", versions, VERSION_COLUMNS)

    _write_json(out / "aa_models.json", {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "provenance_classes": list(PROVENANCE_VALUES),
        "notes": [
            "status=retired means the model is absent from the latest AA catalogue or flagged deprecated",
            "cost_type/time_type/intelligence_type say whether a value is measured, reconstructed or estimated",
            "reconstructed values are never official AA measurements; methodology is in aa_measurements_history",
            "latest_measured_cost_* / latest_measured_time_* hold the newest measured value ever seen, with date and version",
            "latest_index_score_any_version is from the newest index version that scored the model; "
            "scores from different index versions are NOT comparable",
        ],
        "counts": {
            "models": len(models),
            "active": sum(1 for r in models if r["status"] == "active"),
            "retired": sum(1 for r in models if r["status"] == "retired"),
            "measured_cost": sum(r["has_measured_cost"] for r in models),
            "measured_time": sum(r["has_measured_time"] for r in models),
        },
        "models": models,
    })
    # Full history tables are sizeable; their JSON form is gzipped to keep the
    # repository small (CSV stays plain text for spreadsheets and diffing).
    _write_json_gz(out / "aa_measurements_history.json.gz", {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "measurements": measurements,
    })
    _write_json_gz(out / "aa_benchmark_scores.json.gz", {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "comparable_group_note": "compare scores only within one comparable_group; "
                                 "different benchmark or index versions are not directly comparable",
        "scores": scores,
    })
    _write_json(out / "aa_benchmark_versions.json", {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "versions": versions,
    })
    _write_json(out / "aa_missing_data.json", {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "missing": missing,
    })

    counts = status(conn)
    counts.update({
        "exported_at": generated_at,
        "exports": [p.name for p in sorted(out.iterdir()) if p.is_file()],
    })
    return counts


# --------------------------------------------------------------------------- #
# Status report
# --------------------------------------------------------------------------- #

def status(conn) -> dict:
    one = lambda sql, *args: conn.execute(sql, args).fetchone()[0]  # noqa: E731
    snapshots_by_dataset = {
        r["dataset"]: r["n"] for r in conn.execute(
            "SELECT dataset, COUNT(*) AS n FROM snapshots GROUP BY dataset ORDER BY dataset")
    }
    provenance = {
        r["provenance"]: r["n"] for r in conn.execute(
            "SELECT provenance, COUNT(*) AS n FROM observations GROUP BY provenance ORDER BY provenance")
    }
    latest_snap = _latest_catalogue_snapshot(conn)
    latest_at = latest_snap["collected_at"] if latest_snap else None
    return {
        "db_snapshots": one("SELECT COUNT(*) FROM snapshots"),
        "snapshots_by_dataset": snapshots_by_dataset,
        "models": one("SELECT COUNT(*) FROM models"),
        "models_active": one(
            "SELECT COUNT(*) FROM models WHERE deprecated=0 AND last_seen=?", latest_at) if latest_at else 0,
        "models_retired": one(
            "SELECT COUNT(*) FROM models WHERE deprecated=1 OR last_seen IS NOT ?", latest_at) if latest_at else 0,
        "observations": one("SELECT COUNT(*) FROM observations"),
        "observations_by_provenance": provenance,
        "observed_measured_cost": one(
            "SELECT COUNT(*) FROM observations WHERE cost_type='measured'"),
        "observed_measured_time": one(
            "SELECT COUNT(*) FROM observations WHERE time_type='measured'"),
        "observed_reconstructed_cost": one(
            "SELECT COUNT(*) FROM observations WHERE cost_type='reconstructed'"),
        "observed_reconstructed_time": one(
            "SELECT COUNT(*) FROM observations WHERE time_type='reconstructed'"),
        "models_with_measured_cost": one(
            "SELECT COUNT(DISTINCT model_id) FROM observations WHERE cost_type='measured'"),
        "models_with_measured_time": one(
            "SELECT COUNT(DISTINCT model_id) FROM observations WHERE time_type='measured'"),
        "benchmark_scores": one("SELECT COUNT(*) FROM benchmark_scores"),
        "benchmark_versions": one(
            "SELECT COUNT(*) FROM (SELECT DISTINCT benchmark, COALESCE(benchmark_version,'unversioned') FROM benchmark_scores)"),
        "missing_records": one("SELECT COUNT(*) FROM missing_data"),
        "latest_catalogue_at": latest_at,
    }


# --------------------------------------------------------------------------- #
# Convenience: ingest a CSV text/blob into a fresh or existing archive
# --------------------------------------------------------------------------- #

def parse_csv(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))


def ingest_dataset(conn, dataset: str, content: bytes, *, source: str, source_url: str | None,
                   collected_at: str, provenance: str, raw_path: str | None = None,
                   raw_ref: str | None = None, parser: str | None = None,
                   intel_lookup: dict | None = None) -> dict:
    """Parse a dataset payload and store snapshot + observations + scores.

    Returns ``{"snapshot_id", "created", "rows"}``.
    """
    text = content.decode("utf-8-sig", errors="replace")
    if dataset == "api_models":
        payload = json.loads(text)
        snap_id, created = record_snapshot(
            conn, source=source, dataset=dataset, source_url=source_url, collected_at=collected_at,
            content=content, provenance=provenance, raw_path=raw_path, raw_ref=raw_ref,
            row_count=len(payload.get("data") or []), parser=parser or "api_models",
        )
        n = ingest_api_models(conn, payload, snap_id, measured_at=collected_at, source_url=source_url,
                              provenance=provenance) if created else 0
        return {"snapshot_id": snap_id, "created": created, "rows": n}
    if dataset == "api_coding_agents":
        payload = json.loads(text)
        snap_id, created = record_snapshot(
            conn, source=source, dataset=dataset, source_url=source_url, collected_at=collected_at,
            content=content, provenance=provenance, raw_path=raw_path, raw_ref=raw_ref,
            row_count=len(payload.get("data") or []), parser=parser or "api_coding_agents",
        )
        n = ingest_api_coding_agents(conn, payload, snap_id, measured_at=collected_at, source_url=source_url,
                                     provenance=provenance) if created else 0
        return {"snapshot_id": snap_id, "created": created, "rows": n}
    if dataset == "api_decision":
        payload = json.loads(text)
        snap_id, created = record_snapshot(
            conn, source=source, dataset=dataset, source_url=source_url, collected_at=collected_at,
            content=content, provenance=provenance, raw_path=raw_path, raw_ref=raw_ref,
            row_count=len(payload.get("data") or []), parser=parser or "api_decision",
        )
        n = ingest_api_decision(conn, payload, snap_id, measured_at=collected_at, source_url=source_url,
                                provenance=provenance) if created else 0
        return {"snapshot_id": snap_id, "created": created, "rows": n}

    rows = parse_csv(text)
    result = ingest_parsed_rows(
        conn, dataset, rows, content=content, source=source, source_url=source_url,
        collected_at=collected_at, provenance=provenance, raw_path=raw_path, raw_ref=raw_ref,
        parser=parser or dataset, intel_lookup=intel_lookup,
    )
    conn.commit()
    return result


def ingest_parsed_rows(conn, dataset: str, rows: list[dict], *, content: bytes, source: str,
                       source_url: str | None, collected_at: str, provenance: str,
                       raw_path: str | None = None, raw_ref: str | None = None,
                       parser: str | None = None, intel_lookup: dict | None = None) -> dict:
    """Store a snapshot from already-parsed rows (CSV text or archived HTML)."""
    snap_id, created = record_snapshot(
        conn, source=source, dataset=dataset, source_url=source_url, collected_at=collected_at,
        content=content, provenance=provenance, raw_path=raw_path, raw_ref=raw_ref,
        row_count=len(rows), parser=parser or dataset,
    )
    if not created:
        return {"snapshot_id": snap_id, "created": False, "rows": 0}
    common = dict(measured_at=collected_at, source=source, source_url=source_url, provenance=provenance)
    if dataset == "coding_agents":
        n = ingest_coding_agents(conn, rows, snap_id, **common)
    elif dataset == "agentic_models":
        n = ingest_model_rows(conn, rows, snap_id, intel_lookup=intel_lookup, **common)
    elif dataset == "intelligence_index":
        n = ingest_intel_index(conn, rows, snap_id, **common)
    elif dataset == "decision_models":
        n = ingest_decision_models(conn, rows, snap_id, **common)
    else:
        raise ValueError(f"unknown dataset: {dataset}")
    return {"snapshot_id": snap_id, "created": True, "rows": n}
