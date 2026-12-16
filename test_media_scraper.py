import unittest

import json
from src.media_scraper import (
    MIN_ROWS,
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


def _push(payload_text):
    # Embed raw JSON text the way Next.js embeds the pushed chunk string.
    body = payload_text.replace("\\", "\\\\").replace('"', '\\"')
    return '<script>self.__next_f.push([1,"' + body + '"])</script>'


def _blob_html(obj):
    return _push(json.dumps(obj, separators=(",", ":")))


def _decision(n=12):
    return [{"contestantSlug": f"c{i}", "name": f"Model {i}", "hostName": "Host",
             "creatorName": "Creator", "kind": "llm", "indexScore": 100 - i,
             "accuracyIndexScore": 90 - i, "costPerTaskUsd": 0.01 * (i + 1),
             "timePerTaskMs": 60000,
             "scores": {"documentDecisionDecisionScore": 50 + i}} for i in range(n)]


def _stt(n=12):
    return [{"id": f"h{i}", "name": f"Host {i}", "aaWerIndex": 0.05,
             "pricePer1kMinutes": 60,
             "performance": {"medianSpeedFactor": 30},
             "host": {"id": f"host{i}", "name": f"Host {i}"},
             "model": {"id": f"m{i}", "name": f"Model {i}",
                       "creator": {"id": "c", "name": "Creator"}}} for i in range(n)]


def _arena(n=12, price_key="pricePer1mCharacters", extra=None):
    rows = []
    for i in range(n):
        v = {"id": f"id{i}", "name": f"Model {i}", "elo": 1400 - 10 * i,
             "rank": i, "appearances": 100 - i, "releaseDate": "Jan 2026",
             "ciLower": 1390 - 10 * i, "ciUpper": 1410 - 10 * i,
             "creator": {"name": "Creator"}, price_key: 5.0 + i}
        if extra:
            v.update(extra)
        rows.append({"formatted": {"rank": i + 1}, "values": v})
    return rows


def _table_html(top):
    cells = "".join(f"<tr><td>{i+1}</td><td>1</td><td>{nm}</td><td>1 ±1</td>"
                    f"<td>{apps}</td></tr>" for i, (nm, apps) in enumerate(top))
    return "<table><thead><tr><th>#</th></tr></thead>" + cells + "</table>"


class DecisionParserTests(unittest.TestCase):
    def test_flat_rows_sorted_by_index(self):
        result = parse_decision_page(_blob_html({"contestants": _decision()}), "x")
        self.assertEqual(len(result["rows"]), 12)
        r0 = result["rows"][0]
        self.assertEqual(r0["decision_index"], 100)
        self.assertEqual(r0["avg_execution_time_sec"], 60.0)
        self.assertEqual(r0["document_decision"], 50)
        self.assertAlmostEqual(r0["score_per_cost"], 100 / 0.01)
        self.assertAlmostEqual(r0["score_per_minute"], 100.0)

    def test_missing_array_rejected(self):
        with self.assertRaises(ValueError):
            parse_decision_page(_blob_html({"other": []}), "x")

    def test_too_few_rows_rejected(self):
        with self.assertRaises(ValueError):
            parse_decision_page(_blob_html({"contestants": _decision(3)}), "x")


class SttParserTests(unittest.TestCase):
    def test_derived_cost_and_time(self):
        result = parse_stt_page(_blob_html({"defaultSelected": _stt()}), "x")
        r0 = result["rows"][0]
        self.assertEqual(r0["wer_percent"], 5.0)
        self.assertEqual(r0["score_index"], 95.0)
        self.assertEqual(r0["cost_per_audio_hour_usd"], 3.6)
        self.assertEqual(r0["time_per_audio_hour_sec"], 120.0)
        self.assertEqual(r0["host"], "Host 0")

    def test_missing_array_rejected(self):
        with self.assertRaises(ValueError):
            parse_stt_page(_blob_html({"defaultSelected": []}), "x")


class ArenaParserTests(unittest.TestCase):
    def test_tts_price_and_extras(self):
        rows = _arena(extra={"voiceCount": 8, "openWeights": True})
        html = _blob_html({"x": rows}) + _table_html([("Model 0", 100)])
        r0 = parse_tts_page(html, "x")["rows"][0]
        self.assertEqual(r0["model"], "Model 0")
        self.assertEqual(r0["price_per_1m_characters"], 5.0)
        self.assertEqual(r0["voice_count"], 8)

    def test_image_price_column(self):
        rows = _arena(price_key="pricePer1kImages", extra={"isCurrent": True})
        html = _blob_html({"x": rows}) + _table_html([("Model 0", 100)])
        self.assertEqual(parse_image_page(html, "x")["rows"][0]["price_per_1k_images"], 5.0)

    def test_video_price_column(self):
        rows = _arena(price_key="pricePerMinute")
        html = _blob_html({"x": rows}) + _table_html([("Model 0", 100)])
        self.assertEqual(parse_video_page(html, "x")["rows"][0]["price_per_minute"], 5.0)

    def test_ssr_match_beats_longer_snapshot(self):
        good = _arena()
        bad = _arena(15)
        for r in bad:
            r["values"]["appearances"] += 1000
        html = _blob_html({"a": bad, "b": good}) + _table_html([("Model 0", 100)])
        rows = parse_video_page(html, "x")["rows"]
        self.assertEqual(len(rows), 12)
        self.assertEqual(rows[0]["appearances"], 100)

    def test_incoherent_ranks_rejected(self):
        rows = _arena()
        rows[3]["values"]["rank"] = 99
        html = _blob_html({"x": rows}) + _table_html([("Model 0", 100)])
        with self.assertRaises(ValueError):
            parse_video_page(html, "x")

    def test_missing_elo_rejected(self):
        with self.assertRaises(ValueError):
            parse_image_page("<html></html>", "x")

    def test_image_editing_price_column(self):
        rows = _arena(price_key="pricePer1kImages", extra={"isCurrent": True})
        html = _blob_html({"x": rows}) + _table_html([("Model 0", 100)])
        self.assertEqual(parse_image_editing_page(html, "x")["rows"][0]["price_per_1k_images"], 5.0)

    def test_image_to_video_price_column(self):
        rows = _arena(price_key="pricePerMinute")
        html = _blob_html({"x": rows}) + _table_html([("Model 0", 100)])
        self.assertEqual(parse_image_to_video_page(html, "x")["rows"][0]["price_per_minute"], 5.0)

    def test_video_editing_price_column(self):
        rows = _arena(price_key="pricePerMinute")
        html = _blob_html({"x": rows}) + _table_html([("Model 0", 100)])
        self.assertEqual(parse_video_editing_page(html, "x")["rows"][0]["price_per_minute"], 5.0)

    def test_tts_controlled_price_column(self):
        rows = _arena(extra={"voiceCount": 4})
        html = _blob_html({"x": rows}) + _table_html([("Model 0", 100)])
        r0 = parse_tts_controlled_page(html, "x")["rows"][0]
        self.assertEqual(r0["price_per_1m_characters"], 5.0)
        self.assertEqual(r0["voice_count"], 4)


def _stt_streaming(n=12):
    return [{"id": f"h{i}", "name": f"Host {i}", "defaultSelectedStreaming": True,
             "aaWerStreamingIndex": 0.05, "pricePer1kMinutes": 60,
             "timeToFinalTranscriptSeconds": 2.0,
             "host": {"id": f"host{i}", "name": f"Host {i}"},
             "model": {"id": f"m{i}", "name": f"Model {i}", "shortName": f"Model {i}"}}
            for i in range(n)]


def _diarization(n=12):
    return [{"model": {"id": f"m{i}", "name": f"Model {i}", "creator": "Creator",
                       "pricePer1kMinutes": 60},
             "value": 0.05 + i * 0.001, "lower": 0.04, "upper": 0.06}
            for i in range(n)]


def _cyber(n=12):
    return [{"id": f"c{i}", "name": f"Model {i}", "score": 50 - i,
             "creator": {"id": "x", "name": "Creator"},
             "intelligenceIndex": 60 - i, "refusalRate": 0.1,
             "scoreByEvaluation": {"cwe-bench-aa": 0.5, "deepsecbench-aa": 0.4,
                                   "cybergym-e2e-aa": 0.3},
             "costPerTaskByEvaluation": {"cwe-bench-aa": 1.0, "deepsecbench-aa": 2.0,
                                         "cybergym-e2e-aa": 3.0},
             "evalTimePerTask": 999}
            for i in range(n)]


class StreamingParserTests(unittest.TestCase):
    def test_default_selected_and_derived(self):
        hosts = _stt_streaming()
        hosts.append({"id": "z", "defaultSelectedStreaming": False,
                      "aaWerStreamingIndex": 0.01,
                      "model": {"id": "zm", "name": "Z"}, "host": {"name": "Z"}})
        result = parse_stt_streaming_page(_blob_html({"hostModels": hosts}), "x")
        r0 = result["rows"][0]
        self.assertEqual(len(result["rows"]), 12)
        self.assertEqual(r0["wer_percent"], 5.0)
        self.assertEqual(r0["score_index"], 95.0)
        self.assertEqual(r0["latency_sec"], 2.0)
        self.assertEqual(r0["cost_per_audio_hour_usd"], 3.6)

    def test_missing_array_rejected(self):
        with self.assertRaises(ValueError):
            parse_stt_streaming_page(_blob_html({"other": []}), "x")


class DiarizationParserTests(unittest.TestCase):
    def test_rows_array_and_derived(self):
        rows = _diarization()
        result = parse_stt_diarization_page(_blob_html({"rows": rows}), "x")
        r0 = result["rows"][0]
        self.assertEqual(len(result["rows"]), 12)
        self.assertAlmostEqual(r0["wder_percent"], 5.0)
        self.assertAlmostEqual(r0["score_index"], 95.0)
        self.assertAlmostEqual(r0["ci_lower_percent"], 4.0)
        self.assertEqual(r0["cost_per_audio_hour_usd"], 3.6)
        self.assertEqual(r0["creator"], "Creator")

    def test_missing_rows_rejected(self):
        with self.assertRaises(ValueError):
            parse_stt_diarization_page(_blob_html({"other": []}), "x")


class CyberParserTests(unittest.TestCase):
    def test_cost_sum_and_verbatim_time(self):
        result = parse_cyber_page(_blob_html({"x": _cyber()}), "x")
        r0 = result["rows"][0]
        self.assertEqual(len(result["rows"]), 12)
        self.assertEqual(r0["model"], "Model 0")
        self.assertEqual(r0["cwe_bench"], 50.0)
        self.assertEqual(r0["cost_per_task_usd"], 6.0)
        self.assertEqual(r0["eval_time"], 999)
        self.assertAlmostEqual(r0["score_per_cost"], 50 / 6.0)

    def test_missing_array_rejected(self):
        with self.assertRaises(ValueError):
            parse_cyber_page("<html></html>", "x")


if __name__ == "__main__":
    unittest.main()
