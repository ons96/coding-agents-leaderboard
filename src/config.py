"""Configuration loader for the Artificial Analysis coding-agents scraper."""

import os
from pathlib import Path

import yaml

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yaml"


def load_config(path: Path | None = None) -> dict:
    """Load YAML config with environment-variable overrides.

    Env overrides: AA_TARGET_URL, AA_OUTPUT_DIR, AA_OUTPUT_CSV, AA_OUTPUT_XLSX
    """
    cfg_path = path or DEFAULT_CONFIG_PATH
    with open(cfg_path) as f:
        config = yaml.safe_load(f)

    if not isinstance(config, dict):
        raise ValueError(f"Invalid config format in {cfg_path}")

    config.setdefault("target_url", "https://artificialanalysis.ai/agents/coding-agents")
    config.setdefault("output_dir", "data")
    config.setdefault("output_csv_name", "artificial_analysis_coding_agents.csv")
    config.setdefault("output_xlsx_name", "artificial_analysis_coding_agents.xlsx")
    config.setdefault("request_timeout_seconds", 30)
    config.setdefault("request_retries", 3)
    config.setdefault("request_backoff_seconds", 2)
    config.setdefault(
        "user_agent",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    )
    config.setdefault("agentic_target_url", "https://artificialanalysis.ai/models/capabilities/agentic")
    config.setdefault("agentic_output_csv_name", "artificial_analysis_agentic_models.csv")
    config.setdefault("agentic_output_xlsx_name", "artificial_analysis_agentic_models.xlsx")
    # Decision / STT / arena tabs: parsed by src/media_scraper.py (best-effort,
    # last-known-good preserved in main.py like the Search APIs tab).
    config.setdefault("decision_target_url", "https://artificialanalysis.ai/evaluations/artificial-analysis-decision-index")
    config.setdefault("decision_output_csv_name", "artificial_analysis_decision_models.csv")
    config.setdefault("stt_target_url", "https://artificialanalysis.ai/speech-to-text/non-streaming")
    config.setdefault("stt_output_csv_name", "artificial_analysis_speech_to_text.csv")
    config.setdefault("tts_target_url", "https://artificialanalysis.ai/text-to-speech/leaderboard/provider-voice")
    config.setdefault("tts_output_csv_name", "artificial_analysis_text_to_speech.csv")
    config.setdefault("image_target_url", "https://artificialanalysis.ai/image/leaderboard/text-to-image")
    config.setdefault("image_output_csv_name", "artificial_analysis_image_models.csv")
    config.setdefault("video_target_url", "https://artificialanalysis.ai/video/leaderboard/text-to-video")
    config.setdefault("video_output_csv_name", "artificial_analysis_video_models.csv")
    config.setdefault("cyber_target_url", "https://artificialanalysis.ai/evaluations/artificial-analysis-cyber-index")
    config.setdefault("cyber_output_csv_name", "artificial_analysis_cyber_models.csv")
    config.setdefault("stt_streaming_target_url", "https://artificialanalysis.ai/speech-to-text/streaming")
    config.setdefault("stt_streaming_output_csv_name", "artificial_analysis_speech_to_text_streaming.csv")
    config.setdefault("stt_diarization_target_url", "https://artificialanalysis.ai/speech-to-text/non-streaming")
    config.setdefault("stt_diarization_output_csv_name", "artificial_analysis_speech_to_text_diarization.csv")
    config.setdefault("tts_controlled_target_url", "https://artificialanalysis.ai/text-to-speech/leaderboard/controlled-voice")
    config.setdefault("tts_controlled_output_csv_name", "artificial_analysis_text_to_speech_controlled.csv")
    config.setdefault("image_editing_target_url", "https://artificialanalysis.ai/image/leaderboard/editing")
    config.setdefault("image_editing_output_csv_name", "artificial_analysis_image_editing.csv")
    config.setdefault("image_to_video_target_url", "https://artificialanalysis.ai/video/leaderboard/image-to-video")
    config.setdefault("image_to_video_output_csv_name", "artificial_analysis_image_to_video.csv")
    config.setdefault("video_editing_target_url", "https://artificialanalysis.ai/video/leaderboard/video-editing")
    config.setdefault("video_editing_output_csv_name", "artificial_analysis_video_editing.csv")
    config.setdefault("search_api_target_url", "https://artificialanalysis.ai/agents/search-api")

    env_map = {
        "target_url": "AA_TARGET_URL",
        "output_dir": "AA_OUTPUT_DIR",
        "output_csv_name": "AA_OUTPUT_CSV",
        "output_xlsx_name": "AA_OUTPUT_XLSX",
        "agentic_target_url": "AA_AGENTIC_URL",
        "agentic_output_csv_name": "AA_AGENTIC_CSV",
        "agentic_output_xlsx_name": "AA_AGENTIC_XLSX",
        "decision_target_url": "AA_DECISION_URL",
        "decision_output_csv_name": "AA_DECISION_CSV",
        "stt_target_url": "AA_STT_URL",
        "stt_output_csv_name": "AA_STT_CSV",
        "tts_target_url": "AA_TTS_URL",
        "tts_output_csv_name": "AA_TTS_CSV",
        "image_target_url": "AA_IMAGE_URL",
        "image_output_csv_name": "AA_IMAGE_CSV",
        "video_target_url": "AA_VIDEO_URL",
        "video_output_csv_name": "AA_VIDEO_CSV",
        "cyber_target_url": "AA_CYBER_URL",
        "cyber_output_csv_name": "AA_CYBER_CSV",
        "stt_streaming_target_url": "AA_STT_STREAMING_URL",
        "stt_streaming_output_csv_name": "AA_STT_STREAMING_CSV",
        "stt_diarization_target_url": "AA_STT_DIARIZATION_URL",
        "stt_diarization_output_csv_name": "AA_STT_DIARIZATION_CSV",
        "tts_controlled_target_url": "AA_TTS_CONTROLLED_URL",
        "tts_controlled_output_csv_name": "AA_TTS_CONTROLLED_CSV",
        "image_editing_target_url": "AA_IMAGE_EDITING_URL",
        "image_editing_output_csv_name": "AA_IMAGE_EDITING_CSV",
        "image_to_video_target_url": "AA_IMAGE_TO_VIDEO_URL",
        "image_to_video_output_csv_name": "AA_IMAGE_TO_VIDEO_CSV",
        "video_editing_target_url": "AA_VIDEO_EDITING_URL",
        "video_editing_output_csv_name": "AA_VIDEO_EDITING_CSV",
        "search_api_target_url": "AA_SEARCH_API_URL",
    }
    for key, env_var in env_map.items():
        val = os.environ.get(env_var)
        if val:
            config[key] = val

    config["request_timeout_seconds"] = int(config["request_timeout_seconds"])
    config["request_retries"] = int(config["request_retries"])
    config["request_backoff_seconds"] = int(config["request_backoff_seconds"])

    return config
