"""Entrypoint: scrape -> derive -> export CSV/XLSX + site data."""

from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from .config import load_config
from .agentic_scraper import parse_models
from .formatter import save_agentic_outputs, save_outputs
from .logger import setup_logger
from .scraper import fetch_html, parse_agents
from .api_scraper import all_provider_url, discover_provider_ids, parse_search_api_page, SEARCH_COLUMNS
from .media_scraper import (
    CYBER_COLUMNS,
    DECISION_COLUMNS,
    IMAGE_COLUMNS,
    STT_COLUMNS,
    STT_DIARIZATION_COLUMNS,
    STT_STREAMING_COLUMNS,
    TTS_COLUMNS,
    VIDEO_COLUMNS,
    parse_cyber_page,
    parse_decision_page,
    parse_image_editing_page,
    parse_image_page,
    parse_image_to_video_page,
    parse_stt_diarization_page,
    parse_stt_page,
    parse_stt_streaming_page,
    parse_tts_controlled_page,
    parse_tts_page,
    parse_video_editing_page,
    parse_video_page,
)

logger = setup_logger()


def _backfill_models_from_index(df: pd.DataFrame) -> pd.DataFrame:
    """Fill missing agentic cost/time/token columns from the intelligence-index
    full extract.

    The old source page (models/capabilities/agentic) is gone (404); the
    fallback page carries no costPerTask/timePerTaskSeconds. We estimate them
    from the encrypted-dataset canonical token counts + published pricing
    (same x~30 methodology as intel_index_full_extract.py, see README).
    """
    csv_path = Path("data/artificial_analysis_intelligence_index_full.csv")
    if not csv_path.exists():
        logger.warning("No intelligence-index CSV; models tab stays estimate-free")
        return df
    idx = pd.read_csv(csv_path, low_memory=False)
    est_cols = {
        "intelligence_index": "intelligenceIndex",
        "cost_per_task_usd": "est_cost_per_task_usd",
        "cost_input_usd": "est_cost_input_usd",
        "cost_output_usd": "est_cost_output_usd",
        "cost_reasoning_usd": "est_cost_reasoning_usd",
        "avg_execution_time_sec": "est_time_per_task_min",
        "output_tokens": "est_output_tokens_per_task",
        "answer_tokens": "est_answer_tokens_per_task",
        "reasoning_tokens": "est_reasoning_tokens_per_task",
    }

    def _num(value):
        if value is None or value == "":
            return None
        try:
            f = float(value)
        except (TypeError, ValueError):
            return None
        return f if pd.notna(f) else None

    def _missing(row, col):
        return col not in filled.columns or pd.isna(row.get(col)) or row.get(col) == ""

    # The agentic page uses short slugs, while the index also carries effort
    # variants (e.g. gpt-6-3-astra-max). Match the exact display name second.
    by_slug = {str(s): s for s in idx["slug"].dropna().tolist()}
    by_name = {str(n): n for n in idx["name"].dropna().tolist()} if "name" in idx.columns else {}
    idx_by_slug = idx.set_index(idx["slug"].astype(str)).to_dict("index") if len(by_slug) else {}
    idx_by_name = idx.set_index(idx["name"].astype(str)).to_dict("index") if by_name else {}

    filled = df.copy()
    matched = 0
    values = 0
    for i, row in filled.iterrows():
        s = idx_by_slug.get(str(row.get("slug"))) if row.get("slug") in by_slug else None
        if s is None and row.get("model") in by_name:
            s = idx_by_name.get(str(row.get("model")))
        if s is None:
            continue
        matched += 1
        # Fill each missing column on its own. A measured cost must not stop
        # time (or any other field) from being filled; real values always win.
        for col, est_col in est_cols.items():
            if not _missing(row, col):
                continue
            if col == "avg_execution_time_sec":
                # Measured AA time is in seconds; est_time_per_task_min is
                # either that value / 60 or a token-speed estimate in minutes.
                v = _num(s.get("intelligenceIndexTimePerTask"))
                if v is None:
                    est_min = _num(s.get(est_col))
                    v = est_min * 60 if est_min is not None else None
                if v is None:
                    speed = _num(s.get("outputSpeed")) or _num(row.get("output_speed_tps"))
                    tokens = _num(row.get("output_tokens")) or _num(s.get("est_output_tokens_per_task"))
                    if speed and speed > 0 and tokens and tokens > 0:
                        v = tokens / speed
            else:
                v = _num(s.get(est_col))
            if v is not None:
                filled.at[i, col] = v
                values += 1
    logger.info(f"Backfilled {values} values on {matched}/{len(filled)} model rows from intelligence-index data")
    return filled


def run(config: dict | None = None) -> dict:
    config = config or load_config()
    site_path = Path(config["output_dir"]) / "site_data.json"
    prior_search_tab = _load_search_api_tab(site_path)
    prior_media_tabs = {tid: t for tid in ("decision_models", "stt", "tts", "image", "video",
                                          "cyber_models", "stt_streaming", "stt_diarization",
                                          "tts_controlled", "image_editing", "image_to_video",
                                          "video_editing")
                        if (t := _load_tab(site_path, tid))}
    url = config["target_url"]
    logger.info(f"Fetching {url}")
    html = fetch_html(
        url,
        timeout=config["request_timeout_seconds"],
        retries=config["request_retries"],
        backoff=config["request_backoff_seconds"],
        user_agent=config["user_agent"],
    )
    if not html:
        raise SystemExit("Failed to fetch page")

    agents = parse_agents(html)
    if not agents:
        raise SystemExit("No agent rows parsed from page")

    df = pd.DataFrame(agents)
    scrape_date = datetime.now(timezone.utc).isoformat()
    meta = {
        "url": url,
        "scrape_date": scrape_date,
        "row_count": len(df),
        "column_count": len(df.columns),
    }
    csv_path, xlsx_path = save_outputs(
        df, Path(config["output_dir"]), config["output_csv_name"], config["output_xlsx_name"], meta
    )
    print("\n=== Artificial Analysis Coding Agents — scrape summary ===")
    print(f"Rows: {len(df)}  Columns: {len(df.columns)}")
    print(f"CSV:  {csv_path}")
    print(f"XLSX: {xlsx_path}")
    print(f"Scraped: {scrape_date}")
    print("\nTop 5 by Index Score:")
    top = df.sort_values("index_score", ascending=False).head(5)
    for _, r in top.iterrows():
        print(f"  {r['harness']:16s} | {r['model']:24s} | score={r['index_score']:.4f}"
              f" | $/task={r['cost_per_task_usd']:.2f} | t={r['avg_execution_time_sec']:.0f}s")
    print()
    # Agentic models (capabilities) scrape — best-effort; a failure here must
    # not take down the agents leaderboard. If it succeeds we merge a second
    # tab into the unified site payload.
    agentic_url = config.get("agentic_target_url", "https://artificialanalysis.ai/models/capabilities/agentic")
    logger.info(f"Fetching {agentic_url}")
    a_html = fetch_html(
        agentic_url,
        timeout=config["request_timeout_seconds"],
        retries=config["request_retries"],
        backoff=config["request_backoff_seconds"],
        user_agent=config["user_agent"],
    )
    if not a_html:
        logger.warning("Agentic models page fetch failed; site keeps agents tab only")
    else:
        models = parse_models(a_html)
        if not models:
            logger.warning("No model rows parsed from agentic page; site keeps agents tab only")
        else:
            mdf = _backfill_models_from_index(pd.DataFrame(models))
            a_meta = {
                "url": agentic_url,
                "scrape_date": scrape_date,
                "row_count": len(mdf),
                "column_count": len(mdf.columns),
            }
            save_agentic_outputs(
                mdf, Path(config["output_dir"]),
                config["agentic_output_csv_name"], config["agentic_output_xlsx_name"],
                a_meta, meta,
            )
            print("\n=== Artificial Analysis Agentic Models — scrape summary ===")
            print(f"Rows: {len(mdf)}  Columns: {len(mdf.columns)}")
            print("\nTop 5 by Agentic Index:")
            mtop = mdf.sort_values("intelligence_index", ascending=False).head(5)
            for _, r in mtop.iterrows():
                c = r.get('cost_per_task_usd')
                t = r.get('avg_execution_time_sec')
                idx = r.get('intelligence_index')
                name = str(r.get('short_name'))
                cstr = f" | $/task={c:.2f}" if isinstance(c, (int, float)) else ""
                tstr = f" | t={t:.0f}s" if isinstance(t, (int, float)) else ""
                print(f"  {name:42s} | idx={idx:.2f}{cstr}{tstr}")
    # Search APIs tab: best effort, with strict validation and last-known-good
    # preservation.  This runs after the normal formatter has written the
    # unified payload, so a transient source failure cannot blank other tabs.
    search_url = all_provider_url(config["search_api_target_url"]) if config.get("search_api_target_url") else None
    if search_url:
        logger.info(f"Fetching {search_url}")
        s_html = fetch_html(config["search_api_target_url"], timeout=config["request_timeout_seconds"],
                            retries=config["request_retries"], backoff=config["request_backoff_seconds"],
                            user_agent=config["user_agent"])
        if s_html:
            try:
                provider_ids = discover_provider_ids(s_html)
                if len(provider_ids) > 13:
                    search_url = all_provider_url(config["search_api_target_url"], provider_ids)
                    s_html = fetch_html(search_url, timeout=config["request_timeout_seconds"],
                                        retries=config["request_retries"], backoff=config["request_backoff_seconds"],
                                        user_agent=config["user_agent"])
                if not s_html:
                    raise ValueError("expanded Search API provider fetch failed")
                parsed = parse_search_api_page(s_html, search_url)
                _merge_search_api_tab(Path(config["output_dir"]) / "site_data.json", parsed)
                logger.info("Search APIs tab updated with %d rows", len(parsed["rows"]))
            except (ValueError, TypeError) as exc:
                logger.warning("Search APIs scrape rejected; retaining last-known-good data: %s", exc)
        else:
            logger.warning("Search APIs fetch failed; retaining last-known-good data")
    if prior_search_tab and not _load_search_api_tab(site_path):
        _restore_search_api_tab(site_path, prior_search_tab)
    # Decision / STT / arena tabs (TTS, image, video): same best-effort +
    # last-known-good pattern as Search APIs. CSVs land in data/; tabs merge
    # into the unified payload.
    media_specs = [
        ("decision_models", "Decision Models", config.get("decision_target_url"),
         config.get("decision_output_csv_name"), parse_decision_page, DECISION_COLUMNS, _decision_block),
        ("stt", "Speech-to-Text", config.get("stt_target_url"),
         config.get("stt_output_csv_name"), parse_stt_page, STT_COLUMNS, _stt_block),
        ("tts", "Text-to-Speech", config.get("tts_target_url"),
         config.get("tts_output_csv_name"), parse_tts_page, TTS_COLUMNS,
         lambda rows, meta: _arena_block(rows, meta, TTS_COLUMNS, "price_per_1m_characters")),
        ("image", "Image Models", config.get("image_target_url"),
         config.get("image_output_csv_name"), parse_image_page, IMAGE_COLUMNS,
         lambda rows, meta: _arena_block(rows, meta, IMAGE_COLUMNS, "price_per_1k_images")),
        ("video", "Video Models", config.get("video_target_url"),
         config.get("video_output_csv_name"), parse_video_page, VIDEO_COLUMNS,
         lambda rows, meta: _arena_block(rows, meta, VIDEO_COLUMNS, "price_per_minute")),
        ("cyber_models", "Cyber Index", config.get("cyber_target_url"),
         config.get("cyber_output_csv_name"), parse_cyber_page, CYBER_COLUMNS, _cyber_block),
        ("stt_streaming", "STT Streaming", config.get("stt_streaming_target_url"),
         config.get("stt_streaming_output_csv_name"), parse_stt_streaming_page, STT_STREAMING_COLUMNS, _stt_streaming_block),
        ("stt_diarization", "STT Diarization", config.get("stt_diarization_target_url"),
         config.get("stt_diarization_output_csv_name"), parse_stt_diarization_page, STT_DIARIZATION_COLUMNS, _stt_diarization_block),
        ("tts_controlled", "TTS Controlled Voice", config.get("tts_controlled_target_url"),
         config.get("tts_controlled_output_csv_name"), parse_tts_controlled_page, TTS_COLUMNS,
         lambda rows, meta: _arena_block(rows, meta, TTS_COLUMNS, "price_per_1m_characters")),
        ("image_editing", "Image Editing", config.get("image_editing_target_url"),
         config.get("image_editing_output_csv_name"), parse_image_editing_page, IMAGE_COLUMNS,
         lambda rows, meta: _arena_block(rows, meta, IMAGE_COLUMNS, "price_per_1k_images")),
        ("image_to_video", "Image-to-Video", config.get("image_to_video_target_url"),
         config.get("image_to_video_output_csv_name"), parse_image_to_video_page, VIDEO_COLUMNS,
         lambda rows, meta: _arena_block(rows, meta, VIDEO_COLUMNS, "price_per_minute")),
        ("video_editing", "Video Editing", config.get("video_editing_target_url"),
         config.get("video_editing_output_csv_name"), parse_video_editing_page, VIDEO_COLUMNS,
         lambda rows, meta: _arena_block(rows, meta, VIDEO_COLUMNS, "price_per_minute")),
    ]
    for tab_id, label, m_url, csv_name, parser, columns, block_fn in media_specs:
        if not m_url:
            continue
        logger.info(f"Fetching {m_url}")
        m_html = fetch_html(m_url, timeout=config["request_timeout_seconds"],
                            retries=config["request_retries"], backoff=config["request_backoff_seconds"],
                            user_agent=config["user_agent"])
        if not m_html:
            logger.warning("%s fetch failed; retaining last-known-good data", label)
            continue
        try:
            parsed = parser(m_html, m_url)
            rows = parsed["rows"]
            if csv_name:
                pd.DataFrame(rows, columns=columns).to_csv(
                    Path(config["output_dir"]) / csv_name, index=False)
            _merge_tab(site_path, tab_id, label, block_fn(rows, parsed["meta"]))
            logger.info("%s tab updated with %d rows", label, len(rows))
        except (ValueError, TypeError) as exc:
            logger.warning("%s scrape rejected; retaining last-known-good data: %s", label, exc)
    for tab_id, prior in prior_media_tabs.items():
        if not _load_tab(site_path, tab_id):
            _restore_tab(site_path, prior)
    # Full intelligence index (630 models) extraction
    # This runs the separate intelligence extractor and tab builder
    # to ensure the site includes the full intelligence index dataset.
    extract_script = Path(__file__).parent.parent / "intel_index_full_extract.py"
    tab_builder = Path(__file__).parent.parent / "build_index_tab.py"
    out_csv = Path(config["output_dir"]) / "artificial_analysis_intelligence_index_full.csv"

    if extract_script.exists() and tab_builder.exists():
        logger.info("Running full intelligence index extractor...")
        if refresh_intel_index(extract_script, tab_builder, out_csv):
            logger.info("models_full tab rebuilt from fresh data")
        else:
            logger.warning(
                "models_full tab is stale: the extractor could not read its upstream; "
                "the rest of the site was still built"
            )
    else:
        logger.warning("Full intelligence index scripts not found; skipping full index tab")
    return meta


def refresh_intel_index(extract_script: Path, tab_builder: Path, out_csv: Path, runner=None) -> bool:
    """Refresh the full intelligence-index CSV and rebuild its tab.

    The upstream (artificialanalysis.ai) stopped publishing the encrypted
    dataset this extractor decrypts, so the extractor can fail at any time for
    reasons this repo cannot fix. That source feeds one optional tab, so a
    failure here keeps the last good CSV and lets the agents leaderboard, the
    site build and the Pages deploy finish. Returns True when the data is fresh.
    """
    import subprocess
    import sys

    runner = runner or subprocess.run
    try:
        runner([sys.executable, str(extract_script), "--out", str(out_csv)], check=True)
    except (subprocess.CalledProcessError, OSError) as exc:
        logger.warning(
            "Intelligence-index extractor failed (%s); keeping the last good %s",
            exc, out_csv.name,
        )
        # The tab still has to be rebuilt from the CSV on disk, otherwise the
        # models_full tab disappears from the site payload entirely and every
        # consumer of it breaks, which is worse than stale numbers.
        if not out_csv.exists():
            logger.warning("No previous %s to fall back on; skipping the tab", out_csv.name)
            return False
        logger.info("Rebuilding models_full tab from the last good CSV...")
        runner([sys.executable, str(tab_builder)], check=True)
        return False
    logger.info("Building models_full tab...")
    runner([sys.executable, str(tab_builder)], check=True)
    return True


def _load_tab(path: Path, tab_id: str):
    import json
    if not path.exists():
        return None
    try:
        return next((t for t in json.loads(path.read_text()).get("tabs", [])
                     if t.get("id") == tab_id), None)
    except (OSError, ValueError, TypeError):
        return None


def _merge_tab(path: Path, tab_id: str, label: str, block: dict) -> None:
    import json
    payload = json.loads(path.read_text())
    tabs = [t for t in payload.get("tabs", []) if t.get("id") != tab_id]
    tabs.append({"id": tab_id, "label": label, "data": block})
    path.write_text(json.dumps({"tabs": tabs}, indent=2))


def _restore_tab(path: Path, tab: dict) -> None:
    import json
    payload = json.loads(path.read_text())
    tabs = [t for t in payload.get("tabs", []) if t.get("id") != tab.get("id")]
    tabs.append(tab)
    path.write_text(json.dumps({"tabs": tabs}, indent=2))


def _decision_block(rows: list, meta: dict) -> dict:
    labels = {"model": "Model", "name": "Name", "host": "Host", "creator": "Creator", "kind": "Kind",
              "decision_index": "Decision Index", "accuracy_index": "Accuracy Index",
              "cost_per_task_usd": "$/Task", "avg_execution_time_sec": "Time/Task (s)",
              "document_decision": "Document", "evalsafe_onet": "EvalSafe ONET", "when2call": "When2Call",
              "omniscience": "Omniscience", "hle": "HLE", "invariance": "Invariance",
              "score_per_cost": "Score/$", "score_per_minute": "Score/Min"}
    highlights = {"decision_index": "higher", "accuracy_index": "higher",
                  "cost_per_task_usd": "lower", "avg_execution_time_sec": "lower",
                  "document_decision": "higher", "evalsafe_onet": "higher", "when2call": "higher",
                  "omniscience": "higher", "hle": "higher", "invariance": "higher",
                  "score_per_cost": "higher", "score_per_minute": "higher"}
    return {"columns": DECISION_COLUMNS, "labels": labels, "highlights": highlights,
            "col_groups": {"identity": ["model", "host", "creator", "kind"],
                           "quality": ["decision_index", "accuracy_index", "document_decision",
                                       "evalsafe_onet", "when2call", "omniscience", "hle", "invariance"],
                           "cost_speed": ["cost_per_task_usd", "avg_execution_time_sec",
                                          "score_per_cost", "score_per_minute"]},
            "group_order": ["identity", "quality", "cost_speed"],
            "group_labels": {"identity": "Model", "quality": "Quality", "cost_speed": "Cost & Speed"},
            "meta": meta, "rows": rows}


def _stt_block(rows: list, meta: dict) -> dict:
    labels = {"model": "Model", "creator": "Creator", "host": "Host",
              "wer_percent": "WER %", "score_index": "Quality (100-WER)",
              "speed_factor": "Speed Factor", "price_per_1k_minutes": "$/1k Min",
              "cost_per_audio_hour_usd": "$/Audio-Hour", "time_per_audio_hour_sec": "Sec/Audio-Hour",
              "score_per_cost": "Score/$", "score_per_minute": "Score/Min"}
    highlights = {"wer_percent": "lower", "score_index": "higher", "speed_factor": "higher",
                  "price_per_1k_minutes": "lower", "cost_per_audio_hour_usd": "lower",
                  "time_per_audio_hour_sec": "lower", "score_per_cost": "higher",
                  "score_per_minute": "higher"}
    return {"columns": STT_COLUMNS, "labels": labels, "highlights": highlights,
            "col_groups": {"identity": ["model", "creator", "host"],
                           "quality": ["wer_percent", "score_index", "speed_factor"],
                           "cost_speed": ["price_per_1k_minutes", "cost_per_audio_hour_usd",
                                          "time_per_audio_hour_sec", "score_per_cost", "score_per_minute"]},
            "group_order": ["identity", "quality", "cost_speed"],
            "group_labels": {"identity": "Model", "quality": "Quality", "cost_speed": "Cost & Speed"},
            "meta": meta, "rows": rows}


def _stt_streaming_block(rows: list, meta: dict) -> dict:
    labels = {"model": "Model", "creator": "Creator", "host": "Host",
              "wer_percent": "WER %", "score_index": "Quality (100-WER)",
              "latency_sec": "Latency (s)", "price_per_1k_minutes": "$/1k Min",
              "cost_per_audio_hour_usd": "$/Audio-Hour",
              "score_per_cost": "Score/$", "score_per_minute": "Score/Latency-s"}
    highlights = {"wer_percent": "lower", "score_index": "higher", "latency_sec": "lower",
                  "price_per_1k_minutes": "lower", "cost_per_audio_hour_usd": "lower",
                  "score_per_cost": "higher", "score_per_minute": "higher"}
    return {"columns": STT_STREAMING_COLUMNS, "labels": labels, "highlights": highlights,
            "col_groups": {"identity": ["model", "creator", "host"],
                           "quality": ["wer_percent", "score_index", "latency_sec"],
                           "cost_speed": ["price_per_1k_minutes", "cost_per_audio_hour_usd",
                                          "score_per_cost", "score_per_minute"]},
            "group_order": ["identity", "quality", "cost_speed"],
            "group_labels": {"identity": "Model", "quality": "Quality", "cost_speed": "Cost & Speed"},
            "meta": meta, "rows": rows}


def _stt_diarization_block(rows: list, meta: dict) -> dict:
    labels = {"model": "Model", "creator": "Creator",
              "wder_percent": "WDER %", "score_index": "Quality (100-WDER)",
              "ci_lower_percent": "CI Low %", "ci_upper_percent": "CI High %",
              "price_per_1k_minutes": "$/1k Min", "cost_per_audio_hour_usd": "$/Audio-Hour",
              "score_per_cost": "Score/$"}
    highlights = {"wder_percent": "lower", "score_index": "higher",
                  "price_per_1k_minutes": "lower", "cost_per_audio_hour_usd": "lower",
                  "score_per_cost": "higher"}
    return {"columns": STT_DIARIZATION_COLUMNS, "labels": labels, "highlights": highlights,
            "col_groups": {"identity": ["model", "creator"],
                           "quality": ["wder_percent", "score_index", "ci_lower_percent", "ci_upper_percent"],
                           "cost_speed": ["price_per_1k_minutes", "cost_per_audio_hour_usd", "score_per_cost"]},
            "group_order": ["identity", "quality", "cost_speed"],
            "group_labels": {"identity": "Model", "quality": "Quality", "cost_speed": "Cost & Speed"},
            "meta": meta, "rows": rows}


def _cyber_block(rows: list, meta: dict) -> dict:
    labels = {"model": "Model", "creator": "Creator",
              "cyber_index": "Cyber Index", "intelligence_index": "Intelligence Index",
              "cwe_bench": "CWE-Bench %", "deepsecbench": "DeepSecBench %", "cybergym": "CyberGym %",
              "refusal_rate": "Refusal Rate", "cost_per_task_usd": "$/Task (all sub-evals)",
              "eval_time": "Eval Time (as published)", "score_per_cost": "Score/$"}
    highlights = {"cyber_index": "higher", "intelligence_index": "higher",
                  "cwe_bench": "higher", "deepsecbench": "higher", "cybergym": "higher",
                  "refusal_rate": "lower", "cost_per_task_usd": "lower", "score_per_cost": "higher"}
    return {"columns": CYBER_COLUMNS, "labels": labels, "highlights": highlights,
            "col_groups": {"identity": ["model", "creator"],
                           "quality": ["cyber_index", "intelligence_index", "cwe_bench",
                                       "deepsecbench", "cybergym", "refusal_rate"],
                           "cost_speed": ["cost_per_task_usd", "eval_time", "score_per_cost"]},
            "group_order": ["identity", "quality", "cost_speed"],
            "group_labels": {"identity": "Model", "quality": "Quality", "cost_speed": "Cost & Speed"},
            "meta": meta, "rows": rows}


def _arena_block(rows: list, meta: dict, columns: list, price_col: str) -> dict:
    labels = {"model": "Model", "creator": "Creator", "elo": "Elo",
              "ci_lower": "CI Low", "ci_upper": "CI High", "appearances": "Appearances",
              "release_date": "Released", "price_per_1m_characters": "$/1M Chars",
              "price_per_1k_images": "$/1k Images", "price_per_minute": "$/Min",
              "voice_count": "Voices", "open_weights": "Open Weights",
              "is_current": "Current", "open_weights_url": "Open Weights"}
    highlights = {"elo": "higher", "appearances": "higher", price_col: "lower"}
    extras = [c for c in columns if c not in ("model", "creator", "elo", "ci_lower", "ci_upper",
                                              "appearances", "release_date", price_col)]
    return {"columns": columns, "labels": labels, "highlights": highlights,
            "col_groups": {"identity": ["model", "creator"],
                           "quality": ["elo", "ci_lower", "ci_upper", "appearances"],
                           "cost_speed": ["release_date", price_col] + extras},
            "group_order": ["identity", "quality", "cost_speed"],
            "group_labels": {"identity": "Model", "quality": "Elo Rating", "cost_speed": "Price & Info"},
            "meta": meta, "rows": rows}


def _merge_search_api_tab(path: Path, parsed: dict) -> None:
    """Validate and merge a typed Search APIs block into site_data.json."""
    import json
    payload = json.loads(path.read_text())
    rows = parsed["rows"]
    labels = {"provider": "Provider", "artificial_analysis_search_index": "Search Index",
              "baseline_lift": "Baseline Lift", "deepsearchqa_f1": "DeepSearchQA F1",
              "browsecomp_accuracy": "BrowseComp Accuracy", "omniscience_accuracy": "Omniscience Accuracy",
              "search_cost_usd_per_1000_tasks": "Search $/1k Tasks", "model_cost_usd_per_1000_tasks": "Model $/1k Tasks",
              "time_per_task_seconds": "Time/Task (s)", "search_index_per_second": "Search Index / Time (per s)"}
    block = {"columns": SEARCH_COLUMNS, "labels": labels,
             "highlights": {"artificial_analysis_search_index": "higher", "baseline_lift": "higher",
                            "deepsearchqa_f1": "higher", "browsecomp_accuracy": "higher", "omniscience_accuracy": "higher",
                            "search_cost_usd_per_1000_tasks": "lower", "model_cost_usd_per_1000_tasks": "lower",
                            "time_per_task_seconds": "lower", "search_index_per_second": "higher"},
             "col_groups": {"identity": ["provider"], "quality": SEARCH_COLUMNS[1:6], "cost_speed": SEARCH_COLUMNS[6:]},
             "group_order": ["identity", "quality", "cost_speed"],
             "group_labels": {"identity": "Provider", "quality": "Quality", "cost_speed": "Cost & Speed"},
             "meta": {**parsed["meta"], "pricing_evidence": "data/search_api_pricing.json"}, "rows": rows}
    tabs = [t for t in payload.get("tabs", []) if t.get("id") != "search_apis"]
    tabs.append({"id": "search_apis", "label": "Search APIs", "data": block})
    path.write_text(json.dumps({"tabs": tabs}, indent=2))


def _load_search_api_tab(path: Path):
    import json
    if not path.exists():
        return None
    try:
        return next((t for t in json.loads(path.read_text()).get("tabs", [])
                     if t.get("id") == "search_apis"), None)
    except (OSError, ValueError, TypeError):
        return None


def _restore_search_api_tab(path: Path, tab: dict) -> None:
    import json
    payload = json.loads(path.read_text())
    tabs = [t for t in payload.get("tabs", []) if t.get("id") != "search_apis"]
    tabs.append(tab)
    path.write_text(json.dumps({"tabs": tabs}, indent=2))


if __name__ == "__main__":
    run()
