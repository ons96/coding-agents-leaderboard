"""Rebuild raw payloads and archive exports in the current checkout (for CI)."""
import gzip
import hashlib
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(sys.argv[1]).resolve()
OLD_COMMIT = sys.argv[2] if len(sys.argv) > 2 else "04a2e85"
OLD = Path("/tmp/aa-old")

sys.path.insert(0, str(ROOT))
import history_archive as h  # noqa: E402
from src import archive  # noqa: E402

if not OLD.exists():
    subprocess.run(["git", "-C", str(ROOT), "worktree", "add", "--detach", str(OLD), OLD_COMMIT], check=True)

archive_dir = ROOT / "data" / "archive"
raw_dir = archive_dir / "raw"
db = archive_dir / "aa_archive.db"
if db.exists():
    db.unlink()
conn = archive.connect(db)
archive.init_db(conn)

# 1. Git history up to the archive baseline commit (old worktree HEAD).
h.import_git(conn, root=OLD, raw_dir=raw_dir, data_dir=OLD / "data")

# 2. Snapshot the baseline CSVs as raw website payloads and ingest current.
h.ingest_current(conn, data_dir=OLD / "data", raw_dir=raw_dir, root=ROOT)

# 3. Fetch the Wayback payloads that are recorded in the committed manifest/report.
report = json.loads((raw_dir / "wayback_import_report.json").read_text(encoding="utf-8"))
manifest = archive.load_raw_manifest(raw_dir)
by_path = {m["raw_path"]: m for m in manifest if m.get("source") == "wayback"}
jobs = []
# The archived file for 2026-09-01 is the capture at 2026-08-31T16:18:16Z
# (earlier fetch received that capture); pin the timestamp so hashes match.
TIMESTAMP_OVERRIDE = {
    "data/archive/raw/wayback/coding_agents_2026-09-01_bf3110c4.html.gz": "20260831161816",
}


for entry in report:
    if entry.get("status") != "ingested":
        continue
    raw_path = entry["raw_path"]
    m = by_path[raw_path]
    jobs.append((entry["url"], TIMESTAMP_OVERRIDE.get(raw_path, entry["timestamp"]),
                 raw_path, m["dataset"], m.get("parser") or ""))


def fetch(job):
    url, ts, raw_path, dataset, parser = job
    raw = h.wayback_fetch(url, ts, timeout=90, sleep=3.0)
    digest = hashlib.sha256(raw).hexdigest()[:8]
    if digest not in Path(raw_path).name:
        raise SystemExit(f"hash mismatch for {raw_path}: fetched {digest}")
    target = ROOT / raw_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(gzip.compress(raw))
    return raw_path, len(raw)


with ThreadPoolExecutor(max_workers=4) as pool:
    for raw_path, size in pool.map(fetch, jobs):
        print(f"wayback raw {raw_path} ({size} bytes)")

# 4. Re-ingest all stored raw payloads (wayback snapshots).
res = h.import_raw(conn, raw_dir=raw_dir, root=ROOT)
print("import-raw:", json.dumps(res, sort_keys=True)[:500])

# 5. Recover missing values and export.
counts = archive.resolve_missing(conn, reconstruct=True)
print("recover:", json.dumps(counts, sort_keys=True))
summary = archive.export_archive(conn, archive_dir / "exports")
print("export:", json.dumps({k: v for k, v in summary.items() if k != "exports"}, sort_keys=True))
conn.close()
