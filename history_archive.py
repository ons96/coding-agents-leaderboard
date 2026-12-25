#!/usr/bin/env python3
"""Historical archive CLI for Artificial Analysis leaderboard data.

Commands
--------
status          Summarise the archive (snapshots, active/retired models, gaps).
ingest-current  Archive the current data/*.csv snapshots (append-only).
import-git      Backfill every earlier snapshot of the data CSVs from git history.
import-wayback  Backfill archived AA pages from the Internet Archive (polite, resumable).
recover         Identify missing cost/time, recover from history, reconstruct if possible.
export          Write unified CSV + JSON exports to data/archive/exports/.

All commands are safe to re-run: identical content is never stored twice and
earlier snapshots are never overwritten.  Archive lives in data/archive/.
"""

from __future__ import annotations

import argparse
import gzip
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import archive  # noqa: E402
from src.agentic_scraper import parse_models  # noqa: E402
from src.scraper import parse_agents  # noqa: E402

ARCHIVE_DIR = ROOT / "data" / "archive"
DB_PATH = ARCHIVE_DIR / "aa_archive.db"
RAW_DIR = ARCHIVE_DIR / "raw"
EXPORT_DIR = ARCHIVE_DIR / "exports"

# dataset -> (csv file name, ingestor kind)
DATASETS = {
    "coding_agents": "artificial_analysis_coding_agents.csv",
    "agentic_models": "artificial_analysis_agentic_models.csv",
    "intelligence_index": "artificial_analysis_intelligence_index_full.csv",
    "decision_models": "artificial_analysis_decision_models.csv",
}

WAYBACK_TARGETS = {
    "https://artificialanalysis.ai/agents/coding-agents": ("coding_agents", "parse_agents"),
    "https://artificialanalysis.ai/leaderboards/models": ("agentic_models", "parse_models"),
}

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"}


def _open(archive_dir: Path):
    archive_dir = Path(archive_dir)
    db = archive_dir / "aa_archive.db"
    raw = archive_dir / "raw"
    conn = archive.connect(db)
    archive.init_db(conn)
    return conn, db, raw


def _scrape_date(data_dir: Path) -> str:
    meta = data_dir / "scrape_meta.json"
    if meta.exists():
        try:
            value = json.loads(meta.read_text()).get("scrape_date")
            if value:
                return value
        except (OSError, ValueError):
            pass
    return datetime.now(timezone.utc).isoformat()


def _intel_lookup(data_dir: Path) -> dict:
    path = data_dir / DATASETS["intelligence_index"]
    if not path.exists():
        return {}
    rows = archive.parse_csv(path.read_text(encoding="utf-8-sig"))
    return {str(r.get("slug") or "").strip(): r for r in rows if r.get("slug")}


# --------------------------------------------------------------------------- #
# ingest-current
# --------------------------------------------------------------------------- #

def ingest_current(conn, *, data_dir: Path, raw_dir: Path, root: Path, collected_at: str | None = None) -> list[dict]:
    data_dir = Path(data_dir)
    collected_at = collected_at or _scrape_date(data_dir)
    results = []
    for dataset, filename in DATASETS.items():
        path = data_dir / filename
        if not path.exists():
            results.append({"dataset": dataset, "created": False, "rows": 0, "note": "file missing"})
            continue
        content = path.read_bytes()
        raw_path = archive.archive_raw(raw_dir, root, source="aa_website", dataset=dataset,
                                       content=content, collected_at=collected_at, ext=".csv")
        lookup = _intel_lookup(data_dir) if dataset == "agentic_models" else None
        result = archive.ingest_dataset(
            conn, dataset, content, source="aa_website",
            source_url=f"https://artificialanalysis.ai/ (local snapshot {filename})",
            collected_at=collected_at, provenance=archive.PROVENANCE_OFFICIAL_WEBSITE,
            raw_path=raw_path, parser="csv", intel_lookup=lookup,
        )
        result["dataset"] = dataset
        results.append(result)
        print(f"{dataset}: snapshot {result['snapshot_id']} "
              f"({'new, ' + str(result['rows']) + ' rows' if result['created'] else 'unchanged'})")
    conn.commit()
    return results


# --------------------------------------------------------------------------- #
# import-git
# --------------------------------------------------------------------------- #

def _git(root: Path, *args, binary: bool = False):
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace").strip() or "git failed")
    return proc.stdout if binary else proc.stdout.decode("utf-8", "replace")


def import_git(conn, *, root: Path, raw_dir: Path, data_dir: Path | None = None, limit: int | None = None) -> list[dict]:
    """Replay every committed version of each tracked data CSV into the archive."""
    results = []
    for dataset, filename in DATASETS.items():
        rel = f"data/{filename}"
        try:
            log = _git(root, "log", "--reverse", "--format=%H%x09%cI", "--", rel).strip()
        except RuntimeError as exc:
            results.append({"dataset": dataset, "error": str(exc), "snapshots": 0})
            continue
        entries = [line.split("\t", 1) for line in log.splitlines() if "\t" in line]
        if limit:
            entries = entries[-limit:]
        intel_lookup = _intel_lookup(Path(data_dir or (root / "data"))) if dataset == "agentic_models" else None
        created = rows = 0
        for sha, committed_at in entries:
            try:
                content = _git(root, "show", f"{sha}:{rel}", binary=True)
            except RuntimeError:
                continue
            if not content.strip():
                continue
            result = archive.ingest_dataset(
                conn, dataset, content, source="git_history", source_url=f"git:{sha}:{rel}",
                collected_at=committed_at, provenance=archive.PROVENANCE_HISTORICAL,
                raw_path=None, raw_ref=f"git:{sha}:{rel}", parser="csv", intel_lookup=intel_lookup,
            )
            if result["created"]:
                created += 1
                rows += result["rows"]
        conn.commit()
        results.append({"dataset": dataset, "commits": len(entries), "snapshots": created, "rows": rows})
        print(f"{dataset}: {created} historical snapshots from {len(entries)} commits ({rows} observations)")
    return results


# --------------------------------------------------------------------------- #
# import-wayback
# --------------------------------------------------------------------------- #

def _months(start: str, end: str) -> list[str]:
    y, m = (int(p) for p in start.split("-")[:2])
    ey, em = (int(p) for p in end.split("-")[:2])
    out = []
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def _http_get(url: str, timeout: int = 60, retries: int = 3, sleep: float = 3.0) -> bytes:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            return raw
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code == 429:
                time.sleep(max(sleep, 10.0) * (attempt + 1))
                continue
            if exc.code >= 500:
                time.sleep(sleep * (2 ** attempt))
                continue
            raise
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            last_exc = exc
            time.sleep(sleep * (2 ** attempt))
    raise RuntimeError(f"GET failed after {retries + 1} attempts: {url}: {last_exc}")


def wayback_cdx_first(url: str, month: str, *, timeout: int = 45, sleep: float = 3.0) -> str | None:
    """Timestamp of the first 200 HTML snapshot for ``url`` in ``month`` (YYYY-MM)."""
    y, m = month.split("-")
    start = f"{y}{m}01"
    end = f"{y}{m}28" if m == "02" else f"{y}{m}30" if m in {"04", "06", "09", "11"} else f"{y}{m}31"
    cdx = ("http://web.archive.org/cdx/search/cdx?url=" + url + "&output=json&filter=statuscode:200"
           f"&filter=mimetype:text/html&from={start}&to={end}&collapse=timestamp:6&limit=1")
    raw = _http_get(cdx, timeout=timeout, sleep=sleep)
    try:
        rows = json.loads(raw.decode("utf-8", "replace") or "[]")
    except json.JSONDecodeError:
        return None
    return rows[1][1] if len(rows) > 1 else None


def wayback_fetch(url: str, timestamp: str, *, timeout: int = 90, sleep: float = 3.0) -> bytes:
    return _http_get(f"http://web.archive.org/web/{timestamp}id_/{url}", timeout=timeout, sleep=sleep)


def _wayback_time(timestamp: str) -> str:
    return datetime.strptime(timestamp[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat()


def _ingest_wayback(conn, *, dataset: str, parser_name: str, raw: bytes, raw_path: str | None,
                    source_url: str, collected_at: str) -> dict:
    html = raw.decode("utf-8", errors="replace")
    rows = parse_agents(html) if parser_name == "parse_agents" else parse_models(html)
    if not rows:
        return {"snapshot_id": None, "created": False, "rows": 0, "parsed": False}
    result = archive.ingest_parsed_rows(
        conn, dataset, rows, content=raw, source="wayback", source_url=source_url,
        collected_at=collected_at, provenance=archive.PROVENANCE_HISTORICAL,
        raw_path=raw_path, raw_ref=None, parser=parser_name,
    )
    conn.commit()
    result["parsed"] = True
    return result


def import_raw(conn, *, raw_dir: Path, root: Path) -> list[dict]:
    """Re-ingest raw payloads already stored under data/archive/raw/.

    No network: wayback HTML and API JSON files recorded in
    ``raw/manifest.jsonl`` are parsed again so a rebuilt archive DB keeps them.
    """
    results: list[dict] = []
    for entry in archive.load_raw_manifest(raw_dir):
        raw_path = entry.get("raw_path")
        if not raw_path:
            continue
        path = Path(root) / raw_path
        if not path.exists():
            results.append({"raw_path": raw_path, "status": "missing_file"})
            continue
        try:
            raw = gzip.decompress(path.read_bytes())
        except (OSError, EOFError) as exc:
            results.append({"raw_path": raw_path, "status": "error", "note": str(exc)})
            continue
        try:
            if entry.get("source") == "wayback":
                result = _ingest_wayback(
                    conn, dataset=entry["dataset"], parser_name=entry.get("parser") or "",
                    raw=raw, raw_path=raw_path, source_url=entry.get("source_url") or "",
                    collected_at=entry["collected_at"],
                )
                status = "ingested" if result.get("created") else ("unparsed" if not result.get("parsed") else "exists")
                results.append({"raw_path": raw_path, "status": status, "rows": result.get("rows", 0)})
            else:
                result = archive.ingest_dataset(
                    conn, entry["dataset"], raw, source=entry.get("source") or "raw",
                    source_url=entry.get("source_url"), collected_at=entry["collected_at"],
                    provenance=entry.get("provenance") or archive.PROVENANCE_HISTORICAL,
                    raw_path=raw_path, raw_ref=None, parser=entry.get("parser"),
                )
                results.append({"raw_path": raw_path,
                                "status": "ingested" if result["created"] else "exists",
                                "rows": result["rows"]})
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the rest
            results.append({"raw_path": raw_path, "status": "error", "note": str(exc)})
    return results


def import_wayback(conn, *, raw_dir: Path, root: Path, start: str, end: str,
                   targets: dict | None = None, sleep: float = 3.0, max_fetches: int = 40,
                   skip_existing: bool = True) -> list[dict]:
    """Fetch one archived snapshot per month per target URL and ingest it.

    Failures (rate limits, network, parse) are recorded and skipped; they never
    abort the run.  Raw archived HTML is kept gzipped under data/archive/raw/wayback/.
    """
    targets = targets or WAYBACK_TARGETS
    results: list[dict] = []
    fetches = 0
    for url, (dataset, parser_name) in targets.items():
        for month in _months(start, end):
            if fetches >= max_fetches:
                results.append({"url": url, "month": month, "status": "skipped", "note": "max_fetches reached"})
                continue
            try:
                timestamp = wayback_cdx_first(url, month, sleep=sleep)
            except Exception as exc:  # noqa: BLE001 - network failures are data
                results.append({"url": url, "month": month, "status": "error", "note": f"cdx: {exc}"})
                print(f"wayback {month} {url}: cdx error: {exc}")
                continue
            if not timestamp:
                results.append({"url": url, "month": month, "status": "no_snapshot"})
                continue
            source_url = f"https://web.archive.org/web/{timestamp}/{url}"
            if skip_existing and conn.execute(
                "SELECT 1 FROM snapshots WHERE source='wayback' AND source_url=? AND dataset=?",
                (source_url, dataset),
            ).fetchone():
                results.append({"url": url, "month": month, "status": "exists", "timestamp": timestamp})
                continue
            try:
                fetches += 1
                if fetches > 1:
                    time.sleep(sleep)
                raw = wayback_fetch(url, timestamp, sleep=sleep)
                raw_path = archive.archive_raw(raw_dir, root, source="wayback", dataset=dataset,
                                               content=raw, collected_at=_wayback_time(timestamp), ext=".html")
                archive.register_raw_manifest(
                    raw_dir, root, raw_path=raw_path, source="wayback", dataset=dataset,
                    source_url=source_url, collected_at=_wayback_time(timestamp),
                    provenance=archive.PROVENANCE_HISTORICAL, parser=parser_name,
                )
                result = _ingest_wayback(
                    conn, dataset=dataset, parser_name=parser_name, raw=raw, raw_path=raw_path,
                    source_url=source_url, collected_at=_wayback_time(timestamp),
                )
                if not result["parsed"]:
                    results.append({"url": url, "month": month, "status": "unparsed", "timestamp": timestamp,
                                    "raw_path": raw_path})
                    print(f"wayback {month} {dataset}: snapshot {timestamp} had no parseable rows")
                    continue
                results.append({"url": url, "month": month, "status": "ingested" if result["created"] else "exists",
                                "timestamp": timestamp, "snapshot_id": result["snapshot_id"],
                                "rows": result["rows"], "raw_path": raw_path})
                print(f"wayback {month} {dataset}: {timestamp} -> {result['rows']} rows "
                      f"(snapshot {result['snapshot_id']}, {result['created']})")
            except Exception as exc:  # noqa: BLE001
                results.append({"url": url, "month": month, "status": "error", "timestamp": timestamp,
                                "note": str(exc)})
                print(f"wayback {month} {dataset}: snapshot {timestamp} failed: {exc}")
    return results


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _resolve_dir(value: str | None, default: Path) -> Path:
    return Path(value).resolve() if value else default


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Artificial Analysis historical archive")
    parser.add_argument("--archive-dir", default=None, help="archive directory (default data/archive)")
    parser.add_argument("--root", default=None, help="repository root (default: this script's folder)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="summarise the archive")
    sub.add_parser("ingest-current", help="archive current data/*.csv snapshots")
    sub.add_parser("import-git", help="backfill historical snapshots from git history")
    sub.add_parser("import-raw", help="re-ingest raw payloads stored under data/archive/raw (no network)")
    p_wb = sub.add_parser("import-wayback", help="backfill archived AA pages from the Internet Archive")
    p_wb.add_argument("--from", dest="start", default="2026-01", help="first month YYYY-MM")
    p_wb.add_argument("--to", dest="end", default=date.today().strftime("%Y-%m"), help="last month YYYY-MM")
    p_wb.add_argument("--sleep", type=float, default=3.0, help="seconds between archive.org requests")
    p_wb.add_argument("--max-fetches", type=int, default=40)
    p_wb.add_argument("--url", action="append", default=None,
                      help="target URL (repeatable); dataset chosen from default targets")
    p_wb.add_argument("--report", default=None, help="write per-snapshot results JSON here")
    p_rec = sub.add_parser("recover", help="find missing data and reconstruct where possible")
    p_rec.add_argument("--no-reconstruct", action="store_true")
    sub.add_parser("export", help="write CSV/JSON exports")

    args = parser.parse_args(argv)
    root = Path(args.root).resolve() if args.root else ROOT
    archive_dir = _resolve_dir(args.archive_dir, root / "data" / "archive")
    conn, db, raw_dir = _open(archive_dir)

    if args.command == "status":
        print(json.dumps(archive.status(conn), indent=2))
        return 0

    if args.command == "ingest-current":
        ingest_current(conn, data_dir=root / "data", raw_dir=raw_dir, root=root)
        return 0

    if args.command == "import-git":
        import_git(conn, root=root, raw_dir=raw_dir, data_dir=root / "data")
        return 0

    if args.command == "import-raw":
        results = import_raw(conn, raw_dir=raw_dir, root=root)
        summary: dict[str, int] = {}
        for r in results:
            summary[r["status"]] = summary.get(r["status"], 0) + 1
        print("import-raw:", json.dumps(summary, sort_keys=True))
        return 0

    if args.command == "import-wayback":
        targets = WAYBACK_TARGETS
        if args.url:
            targets = {u: WAYBACK_TARGETS[u] for u in args.url if u in WAYBACK_TARGETS}
            missing = [u for u in args.url if u not in WAYBACK_TARGETS]
            if missing:
                parser.error(f"unknown --url (known: {', '.join(WAYBACK_TARGETS)}): {', '.join(missing)}")
        results = import_wayback(conn, raw_dir=raw_dir, root=root, start=args.start, end=args.end,
                                 targets=targets, sleep=args.sleep, max_fetches=args.max_fetches)
        summary: dict[str, int] = {}
        for r in results:
            summary[r["status"]] = summary.get(r["status"], 0) + 1
        print("wayback summary:", json.dumps(summary, sort_keys=True))
        if args.report:
            Path(args.report).parent.mkdir(parents=True, exist_ok=True)
            Path(args.report).write_text(json.dumps(results, indent=2) + "\n")
        return 0

    if args.command == "recover":
        counts = archive.resolve_missing(conn, reconstruct=not args.no_reconstruct)
        print("recover:", json.dumps(counts, sort_keys=True))
        return 0

    if args.command == "export":
        counts = archive.export_archive(conn, archive_dir / "exports")
        print(json.dumps(counts, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
