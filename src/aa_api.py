"""Official Artificial Analysis Data API v2 client and collector.

Docs: https://artificialanalysis.ai/data-api/docs  (OpenAPI: /api/v2/openapi)

Tiers (from the docs):
  Free        language models list (headline indices, median performance,
              input/output prices) + free media endpoints, 100 requests/24h
  Pro         every model-level endpoint (detail, full pricing, percentiles),
              coding agents leaderboard, 500 requests/24h
  Commercial  Pro + provider-level data, performance over time, raw measurements

The API needs an ``AA_API_KEY`` key sent in the ``x-api-key`` header.  Without a
key nothing is requested; the collector simply reports that it is skipped.  A
403 on a Pro endpoint is recorded as "tier does not cover it" and is not an
error.  Raw responses are stored verbatim so later re-parsing never needs the
API again.

Requests are kept small on purpose: one call for the models list on Pro, two on
Free, plus the coding-agents and decision leaderboards.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx

from . import archive
from .logger import setup_logger

logger = setup_logger()

DEFAULT_BASE_URL = "https://artificialanalysis.ai"

# endpoint name -> (api path, archive dataset)
ENDPOINTS = {
    "models": ("/api/v2/language/models", "api_models"),
    "models_free": ("/api/v2/language/models/free", "api_models"),
    "coding_agents": ("/api/v2/language/agents/coding", "api_coding_agents"),
    "decision": ("/api/v2/language/decision", "api_decision"),
}

HTTP_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "coding-agents-leaderboard-archive/1.0",
}


class AAAPIError(Exception):
    def __init__(self, message: str, *, status: int | None = None, body: str | None = None):
        super().__init__(message)
        self.status = status
        self.body = body

    @property
    def forbidden(self) -> bool:
        return self.status in (401, 403)


class AAAPIClient:
    """Minimal blocking client for the v2 Data API."""

    def __init__(self, api_key: str, *, base_url: str = DEFAULT_BASE_URL, timeout: float = 45.0,
                 retries: int = 2, backoff: float = 2.0, sleep=time.sleep):
        if not api_key:
            raise ValueError("api_key is required")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.sleep = sleep

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = self.base_url + path
        headers = {**HTTP_HEADERS, "x-api-key": self.api_key}
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                resp = httpx.get(url, params=params, headers=headers, timeout=self.timeout, follow_redirects=True)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt < self.retries:
                    self.sleep(self.backoff * (2 ** attempt))
                    continue
                raise AAAPIError(f"request failed: {exc}") from exc
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError as exc:
                    raise AAAPIError(f"invalid JSON from {path}", status=200, body=resp.text[:500]) from exc
            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After")
                try:
                    wait = float(retry_after) if retry_after else self.backoff * (2 ** attempt)
                except ValueError:
                    wait = self.backoff * (2 ** attempt)
                last_error = AAAPIError("rate limit exhausted (429)", status=429, body=resp.text[:500])
                if attempt < self.retries:
                    self.sleep(min(wait, 60.0))
                    continue
                raise last_error
            if resp.status_code >= 500 and attempt < self.retries:
                last_error = AAAPIError(f"server error {resp.status_code}", status=resp.status_code,
                                        body=resp.text[:500])
                self.sleep(self.backoff * (2 ** attempt))
                continue
            raise AAAPIError(f"HTTP {resp.status_code} for {path}", status=resp.status_code,
                             body=resp.text[:500])
        raise last_error or AAAPIError(f"request failed: {path}")

    def fetch_paginated(self, path: str, *, max_pages: int = 20) -> dict:
        """Fetch every page of a list endpoint and merge ``data``."""
        payload = self._get(path, params={"page": 1})
        if not isinstance(payload, dict):
            raise AAAPIError(f"unexpected response shape for {path}")
        merged = dict(payload)
        items = list(payload.get("data") or [])
        pagination = payload.get("pagination") if isinstance(payload.get("pagination"), dict) else {}
        page = 1
        while page < max_pages:
            has_more = bool(pagination.get("has_more"))
            total_pages = pagination.get("total_pages")
            if not has_more and not (isinstance(total_pages, int) and page < total_pages):
                break
            page += 1
            nxt = self._get(path, params={"page": page})
            if not isinstance(nxt, dict) or not isinstance(nxt.get("data"), list):
                break
            items.extend(nxt.get("data") or [])
            pagination = nxt.get("pagination") if isinstance(nxt.get("pagination"), dict) else {}
            if not nxt.get("data"):
                break
        merged["data"] = items
        merged["pages_fetched"] = page
        return merged


def collect(client: AAAPIClient) -> dict:
    """Call the documented endpoints once each, tolerating tier restrictions.

    Returns ``{name: {"endpoint", "ok", "status", "payload", "error"}}``.
    """
    results: dict[str, dict] = {}

    def run(name: str) -> dict:
        path, _ = ENDPOINTS[name]
        try:
            payload = client.fetch_paginated(path)
            return {"endpoint": path, "ok": True, "status": 200, "payload": payload, "error": None}
        except AAAPIError as exc:
            return {"endpoint": path, "ok": False, "status": exc.status, "payload": None, "error": str(exc)}

    # Models list: Pro endpoint first (1 call); fall back to the free endpoint
    # only when the tier does not cover Pro (403) or the key is not accepted.
    models = run("models")
    if not models["ok"] and models["status"] == 403:
        logger.info("Pro models endpoint returned 403; using the free models endpoint")
        models = run("models_free")
    results["models"] = models

    for name in ("coding_agents", "decision"):
        outcome = run(name)
        if not outcome["ok"]:
            logger.warning("%s endpoint unavailable (%s): %s", name, outcome["status"], outcome["error"])
        results[name] = outcome
    return results


def save_and_ingest(conn, results: dict, *, raw_dir: Path, root: Path, collected_at: str,
                    base_url: str = DEFAULT_BASE_URL) -> dict:
    """Write raw responses to disk and ingest successful payloads into the archive."""
    summary = {}
    for name, outcome in results.items():
        entry = {"endpoint": outcome["endpoint"], "ok": outcome["ok"], "status": outcome["status"],
                 "error": outcome["error"]}
        payload = outcome.get("payload")
        if outcome["ok"] and isinstance(payload, dict):
            path, dataset = ENDPOINTS[name]
            content = json.dumps(payload, sort_keys=True).encode()
            raw_path = archive.archive_raw(raw_dir, root, source="aa_api", dataset=dataset,
                                           content=content, collected_at=collected_at, ext=".json")
            source_url = base_url.rstrip("/") + path
            ingested = archive.ingest_dataset(
                conn, dataset, content, source="aa_api", source_url=source_url,
                collected_at=collected_at, provenance=archive.PROVENANCE_OFFICIAL_API,
                raw_path=raw_path, parser="aa_api",
            )
            archive.register_raw_manifest(
                raw_dir, root, raw_path=raw_path, source="aa_api", dataset=dataset,
                source_url=source_url, collected_at=collected_at,
                provenance=archive.PROVENANCE_OFFICIAL_API, parser="aa_api",
            )
            entry.update({"dataset": dataset, "snapshot_id": ingested["snapshot_id"],
                          "created": ingested["created"], "rows": ingested["rows"], "raw_path": raw_path})
        summary[name] = entry
    conn.commit()
    return summary
