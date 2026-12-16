"""Parsers for Artificial Analysis decision / speech / arena leaderboards.

Split: LLM leaderboards (decision, STT) have plain array payloads; the
arena boards (TTS, image, video) embed ``{formatted, formattedEloInterval,
values}`` rows many times over, in many snapshot arrays. The parser selects
the one coherent array (unique ids, contiguous ranks, Elo monotonic by rank)
that best matches the server-rendered table's top rows. Strict validation
(min rows, unique ids, required fields) raises ValueError so main.py keeps
the last-known-good tab on any bad scrape.
"""
import json
import re
from datetime import datetime, timezone

MIN_ROWS = 10

# --------------------------------------------------------------------------- #
# Shared RSC helpers
# --------------------------------------------------------------------------- #


def _decoded_blob(html):
    """Concatenate decoded Next.js RSC push payloads (per-part failures skipped)."""
    parts = re.findall(r'self\.__next_f\.push\(\[1,"((?:\\.|[^"\\])*)"]\)', html)
    out = []
    for part in parts:
        try:
            out.append(json.loads('"' + part + '"'))
        except (ValueError, TypeError):
            continue
    return "".join(out)


def _array_at(blob, key):
    """raw_decode the JSON array that follows ``"key":`` in the blob, or None."""
    marker = f'"{key}":'
    pos = blob.find(marker)
    if pos < 0:
        return None
    try:
        arr, _ = json.JSONDecoder().raw_decode(blob[pos + len(marker):])
    except (ValueError, TypeError):
        return None
    return arr if isinstance(arr, list) else None


def _meta(source_url, row_count):
    return {
        "url": source_url,
        "scrape_date": datetime.now(timezone.utc).isoformat(),
        "row_count": row_count,
    }


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


# --------------------------------------------------------------------------- #
# Decision Index
# --------------------------------------------------------------------------- #

DECISION_COLUMNS = [
    "model", "name", "host", "creator", "kind",
    "decision_index", "accuracy_index", "cost_per_task_usd", "avg_execution_time_sec",
    "document_decision", "evalsafe_onet", "when2call", "omniscience", "hle", "invariance",
    "score_per_cost", "score_per_minute",
]

_DECISION_SCORES = {
    "document_decision": "documentDecisionDecisionScore",
    "evalsafe_onet": "evalsafeOnetDecisionScore",
    "when2call": "when2callDecisionScore",
    "omniscience": "omniscienceDecisionScore",
    "hle": "hleDecisionScore",
    "invariance": "invarianceSymmetry",
}


def parse_decision_page(html, source_url):
    """Parse the Decision Index page into flat rows (contestants array)."""
    contestants = _array_at(_decoded_blob(html), "contestants")
    if not contestants:
        raise ValueError("decision contestants array not found")
    rows = []
    seen = set()
    for c in contestants:
        if not isinstance(c, dict):
            continue
        slug = c.get("contestantSlug")
        index = c.get("indexScore")
        if not slug or slug in seen or not _is_num(index):
            continue
        seen.add(slug)
        scores = c.get("scores") or {}
        minutes = c["timePerTaskMs"] / 60000 if _is_num(c.get("timePerTaskMs")) else None
        cost = c.get("costPerTaskUsd") if _is_num(c.get("costPerTaskUsd")) else None
        row = {
            "model": c.get("name") or slug,
            "name": c.get("name"),
            "host": c.get("hostName"),
            "creator": c.get("creatorName"),
            "kind": c.get("kind"),
            "decision_index": index,
            "accuracy_index": c.get("accuracyIndexScore"),
            "cost_per_task_usd": cost,
            "avg_execution_time_sec": c["timePerTaskMs"] / 1000 if _is_num(c.get("timePerTaskMs")) else None,
            "score_per_cost": index / cost if cost else None,
            "score_per_minute": index / minutes if minutes else None,
        }
        for col, key in _DECISION_SCORES.items():
            row[col] = scores.get(key)
        rows.append(row)
    if len(rows) < MIN_ROWS:
        raise ValueError(f"decision rows {len(rows)} below minimum {MIN_ROWS}")
    rows.sort(key=lambda r: -r["decision_index"])
    return {"rows": rows, "meta": _meta(source_url, len(rows))}


# --------------------------------------------------------------------------- #
# Speech-to-Text (non-streaming)
# --------------------------------------------------------------------------- #

STT_COLUMNS = [
    "model", "creator", "host",
    "wer_percent", "score_index", "speed_factor", "price_per_1k_minutes",
    "cost_per_audio_hour_usd", "time_per_audio_hour_sec",
    "score_per_cost", "score_per_minute",
]


def parse_stt_page(html, source_url):
    """Parse the non-streaming STT page (defaultSelected host objects only)."""
    hosts = _array_at(_decoded_blob(html), "defaultSelected")
    if not hosts:
        raise ValueError("STT defaultSelected array not found")
    rows = []
    seen = set()
    for h in hosts:
        if not isinstance(h, dict):
            continue
        model = h.get("model") or {}
        host = h.get("host") or {}
        mid = model.get("id") or h.get("id")
        wer = h.get("aaWerIndex")
        if not mid or mid in seen or not _is_num(wer):
            continue
        seen.add(mid)
        perf = h.get("performance") or {}
        speed = perf.get("medianSpeedFactor")
        price1k = h.get("pricePer1kMinutes")
        wer_pct = wer * 100
        score = 100 - wer_pct
        cost_hour = price1k * 60 / 1000 if _is_num(price1k) else None
        time_sec = 3600 / speed if _is_num(speed) and speed else None
        rows.append({
            "model": model.get("name") or h.get("name"),
            "creator": (model.get("creator") or {}).get("name"),
            "host": host.get("name"),
            "wer_percent": wer_pct,
            "score_index": score,
            "speed_factor": speed,
            "price_per_1k_minutes": price1k,
            "cost_per_audio_hour_usd": cost_hour,
            "time_per_audio_hour_sec": time_sec,
            "score_per_cost": score / cost_hour if cost_hour else None,
            "score_per_minute": score / (time_sec / 60) if time_sec else None,
        })
    if len(rows) < MIN_ROWS:
        raise ValueError(f"STT rows {len(rows)} below minimum {MIN_ROWS}")
    rows.sort(key=lambda r: -r["score_index"])
    return {"rows": rows, "meta": _meta(source_url, len(rows))}


# --------------------------------------------------------------------------- #
# Arena boards (TTS / image / video): {formatted, formattedEloInterval, values}
# --------------------------------------------------------------------------- #

TTS_COLUMNS = [
    "model", "creator", "elo", "ci_lower", "ci_upper", "appearances",
    "release_date", "price_per_1m_characters", "voice_count", "open_weights",
]
IMAGE_COLUMNS = [
    "model", "creator", "elo", "ci_lower", "ci_upper", "appearances",
    "release_date", "price_per_1k_images", "is_current", "open_weights_url",
]
VIDEO_COLUMNS = [
    "model", "creator", "elo", "ci_lower", "ci_upper", "appearances",
    "release_date", "price_per_minute", "is_current", "open_weights_url",
]


def _ssr_top(html, limit=6):
    """Top (name, appearances) rows from the server-rendered leaderboard table."""
    no_script = re.sub(r"<script.*?</script>", " ", html, flags=re.S)
    pos = no_script.find("<table")
    if pos < 0:
        return []
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", no_script[pos:pos + 120000], re.S)
    top = []
    for r in rows[1:]:  # rows[0] is the header
        cells = re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)
        clean = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip() for c in cells]
        clean = [c for c in clean if c]
        if len(clean) < 3:
            continue
        apps = clean[4] if len(clean) > 4 else ""
        apps = apps.replace(",", "")
        top.append((clean[2], int(apps) if apps.isdigit() else None))
        if len(top) >= limit:
            break
    return top


def _arena_rows(html):
    """Pick the arena array matching the SSR-rendered table top rows.

    Score by leading (name, appearances) matches against the rendered table
    first; length only breaks ties, earliest blob position last. (The
    biggest embedded array is a different snapshot than the rendered page.)
    """
    blob = _decoded_blob(html)
    dec = json.JSONDecoder()
    cands = []
    for m in re.finditer(re.escape('[{"formatted":'), blob):
        try:
            arr, _ = dec.raw_decode(blob[m.start():])
        except (ValueError, TypeError):
            continue
        if not isinstance(arr, list) or len(arr) < MIN_ROWS:
            continue
        vals = []
        ok = True
        for row in arr:
            if not isinstance(row, dict):
                ok = False
                break
            v = row.get("values") or {}
            f = row.get("formatted") or {}
            if v.get("id") is None or not v.get("name") or not _is_num(v.get("elo")):
                ok = False
                break
            vals.append((v, f))
        if not ok:
            continue
        if len({v["id"] for v, _ in vals}) != len(vals):
            continue
        by_vrank = sorted(vals, key=lambda p: p[0].get("rank", 10**9))
        if [v["rank"] for v, _ in by_vrank] != list(range(len(vals))):
            continue
        if sorted(f.get("rank") for _, f in vals) != list(range(1, len(vals) + 1)):
            continue
        if any(by_vrank[i][0]["elo"] < by_vrank[i + 1][0]["elo"] for i in range(len(by_vrank) - 1)):
            continue
        cands.append((m.start(), [v for v, _ in by_vrank]))
    if not cands:
        return []
    top = _ssr_top(html)
    scored = []
    for s, c in cands:
        hits = 0
        for i, (nm, apps) in enumerate(top):
            if i < len(c) and c[i].get("name") == nm and (apps is None or c[i].get("appearances") == apps):
                hits += 1
            else:
                break
        scored.append((hits, len(c), -s, c))
    scored.sort(key=lambda t: (t[0], t[1], t[2]), reverse=True)
    return scored[0][3]

def _creator_name(v):
    creator = v.get("creator")
    if isinstance(creator, dict):
        return creator.get("name")
    return creator


def _parse_arena(html, source_url, columns, price_col, price_src, extra_map):
    values_list = _arena_rows(html)
    rows = []
    seen_ranks = set()
    for v in values_list:
        elo = v.get("elo")
        if not _is_num(elo) or not v.get("name"):
            continue
        rank = v.get("rank")
        if rank is not None:
            if rank in seen_ranks:
                continue
            seen_ranks.add(rank)
        row = {
            "model": v.get("name"),
            "creator": _creator_name(v),
            "elo": elo,
            "ci_lower": v.get("ciLower") if _is_num(v.get("ciLower")) else None,
            "ci_upper": v.get("ciUpper") if _is_num(v.get("ciUpper")) else None,
            "appearances": v.get("appearances"),
            "release_date": v.get("releaseDate"),
            price_col: v.get(price_src),
        }
        for col, src in extra_map.items():
            row[col] = v.get(src)
        rows.append(row)
    if len(rows) < MIN_ROWS:
        raise ValueError(f"arena rows {len(rows)} below minimum {MIN_ROWS}")
    rows.sort(key=lambda r: -r["elo"])
    return {"rows": rows, "meta": _meta(source_url, len(rows))}


def parse_tts_page(html, source_url):
    return _parse_arena(html, source_url, TTS_COLUMNS, "price_per_1m_characters",
                        "pricePer1mCharacters",
                        {"voice_count": "voiceCount", "open_weights": "openWeights"})


def parse_image_page(html, source_url):
    return _parse_arena(html, source_url, IMAGE_COLUMNS, "price_per_1k_images",
                        "pricePer1kImages",
                        {"is_current": "isCurrent", "open_weights_url": "openWeightsUrl"})


def parse_video_page(html, source_url):
    return _parse_arena(html, source_url, VIDEO_COLUMNS, "price_per_minute",
                        "pricePerMinute",
                        {"is_current": "isCurrent", "open_weights_url": "openWeightsUrl"})
