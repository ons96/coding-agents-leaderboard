#!/usr/bin/env python3
"""Collect Artificial Analysis data from the official Data API v2.

Usage:
    AA_API_KEY=... python aa_api_collect.py [--archive-dir data/archive] [--dry-run]

Without ``AA_API_KEY`` the script does nothing and exits 0 (the daily workflow
keeps using the website snapshot path).  With a key it fetches the models list
(Pro ``/language/models`` or the Free ``/language/models/free`` fallback), the
coding-agents leaderboard and the decision index, stores the raw JSON under
``data/archive/raw/api/<collected_at>/``, and appends measurements to
``data/archive/aa_archive.db`` with provenance ``official_aa_api``.

Free tier (100 req/24h): 2 calls (free models list + decision index; coding
agents returns 403 on Free and is recorded as unavailable).
Pro tier (500 req/24h): 3 calls (models, coding agents, decision).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import aa_api, archive  # noqa: E402
from src.logger import setup_logger  # noqa: E402

logger = setup_logger()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Official Artificial Analysis Data API v2 collector")
    parser.add_argument("--archive-dir", default=None, help="archive directory (default data/archive)")
    parser.add_argument("--root", default=None, help="repository root (default: script folder)")
    parser.add_argument("--base-url", default=aa_api.DEFAULT_BASE_URL)
    parser.add_argument("--dry-run", action="store_true", help="fetch and print status without archiving")
    args = parser.parse_args(argv)

    api_key = (os.environ.get("AA_API_KEY") or "").strip()
    if not api_key:
        print("AA_API_KEY is not set: skipping official AA Data API collection "
              "(set the repository secret AA_API_KEY to enable it).")
        return 0

    root = Path(args.root).resolve() if args.root else ROOT
    archive_dir = Path(args.archive_dir).resolve() if args.archive_dir else root / "data" / "archive"
    collected_at = datetime.now(timezone.utc).isoformat()

    client = aa_api.AAAPIClient(api_key, base_url=args.base_url)
    try:
        results = aa_api.collect(client)
    except Exception as exc:  # noqa: BLE001 - never break the daily pipeline
        logger.warning("AA API collection failed: %s", exc)
        return 0

    for name, outcome in results.items():
        print(f"{name}: endpoint={outcome['endpoint']} ok={outcome['ok']} status={outcome['status']}"
              + (f" error={outcome['error']}" if outcome["error"] else ""))

    if args.dry_run:
        return 0

    archive_dir.mkdir(parents=True, exist_ok=True)
    conn = archive.connect(archive_dir / "aa_archive.db")
    archive.init_db(conn)
    try:
        summary = aa_api.save_and_ingest(
            conn, results, raw_dir=archive_dir / "raw", root=root,
            collected_at=collected_at, base_url=args.base_url,
        )
    finally:
        conn.close()

    status_dir = archive_dir / "raw" / "api" / collected_at[:10]
    status_dir.mkdir(parents=True, exist_ok=True)
    (status_dir / f"collect_{collected_at.replace(':', '').replace('.', '')}.json").write_text(
        json.dumps({"collected_at": collected_at, "summary": summary}, indent=2) + "\n")
    for name, entry in summary.items():
        if entry.get("ok"):
            print(f"{name}: snapshot {entry['snapshot_id']} "
                  f"({'new, ' + str(entry['rows']) + ' rows' if entry['created'] else 'unchanged'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
