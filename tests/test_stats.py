"""Readonly performance summaries must not expose raw logs or invent missing measurements."""
import hashlib
import importlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_draw import stubs
with patch.dict("sys.modules", stubs):
    stats = importlib.import_module("ling_core.tools.stats")


class StatsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "turns.db"
        self.db = sqlite3.connect(self.path)
        self.db.execute("create table turns(chat text, started real, data text)")
        self.addCleanup(self.db.close)

    def add(self, chat, started, data):
        self.db.execute("insert into turns values(?,?,?)", (chat, started, json.dumps(data)))
        self.db.commit()

    def test_current_chat_only_readonly_numeric_whitelist(self):
        self.add("other", 100, {"raw": "OTHER_SECRET", "seconds": 999, "shadow": False})
        self.add("g", 101, {"pipeline_version": "v3.13", "model": "m", "shadow": False, "seconds": 4,
            "raw": "RAW_SECRET", "input": "PROMPT_SECRET", "error": "", "tools": [{"seconds": .5, "args": "TOOL_SECRET"}],
            "grounding_checks": [], "model_calls": [{"provider": "p", "kind": "answer", "seconds": 2}],
            "delivery": {"status": "finished", "last_input_at": 100, "requests": [
                {"ok": True, "ack_at": 105, "api_seconds": .1, "queued_seconds": .5,
                 "gap_after_previous_request_seconds": .5, "text": "SEND_SECRET"}]}})
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        result = stats.read_stats(self.path, "g", 0, 30)
        self.assertEqual(before, hashlib.sha256(self.path.read_bytes()).hexdigest())
        serialized = json.dumps(result)
        self.assertNotIn("SECRET", serialized)
        self.assertEqual(result["sample_turns"], 1)
        group = result["groups"][0]
        self.assertEqual(group["first_reply_ack"]["median_seconds"], 5)
        self.assertEqual(group["llm_calls"][0]["duration"]["median_seconds"], 2)
        self.assertEqual(group["send_api"]["median_seconds"], .1)
        self.assertEqual(group["tool_totals"]["median_seconds"], .5)
        self.assertEqual(group["tool_totals"]["recorded_calls"], 1)
        self.assertEqual(group["grounding_totals"]["recorded_calls"], 0)
        self.assertEqual(group["grounding_totals"]["sample_unit"], "turn")

    def test_progress_and_final_are_measured_from_the_original_request(self):
        self.add("g", 100, {"pipeline_version": "v3.14", "shadow": False,
            "delivery": {"progress_input_at": 100, "last_input_at": 108, "progress_request_count": 1,
                         "requests": [{"ok": True, "ack_at": 102}, {"ok": True, "ack_at": 113}]}})
        result = stats.read_stats(self.path, "g", 0, 5)
        self.assertEqual(result["recent"][0]["first_reply_ack_seconds"], 2)
        self.assertEqual(result["recent"][0]["first_final_ack_seconds"], 13)

    def test_legacy_missing_fields_and_live_shadow_versions_remain_separate(self):
        self.add("g", 100, {"seconds": 3, "shadow": True})
        self.add("g", 101, {"pipeline_version": "v3.13", "model": "m", "seconds": 1, "shadow": False,
                            "tools": [{"seconds": None}], "grounding_checks": [], "model_calls": []})
        result = stats.read_stats(self.path, "g", 0, 30)
        self.assertEqual({(g["pipeline"], g["mode"]) for g in result["groups"]}, {("v3.3", "shadow"), ("v3.13", "live")})
        for group in result["groups"]:
            self.assertEqual(group["first_reply_ack"]["n"], 0)
            self.assertIsNone(group["send_api"]["median_seconds"])
        new = next(g for g in result["groups"] if g["pipeline"] == "v3.13")
        self.assertEqual(new["tool_totals"]["n"], 0)

    def test_window_and_sampling_limit_are_explicit(self):
        for n in range(6):
            self.add("g", 100+n, {"seconds": n, "shadow": False})
        result = stats.read_stats(self.path, "g", 102, 2)
        self.assertEqual(result["sample_turns"], 2)
        self.assertTrue(result["older_matching_turns_omitted"])
        self.assertEqual([r["turn"] for r in result["recent"]], [6, 5])
        self.assertEqual(stats.read_stats(self.path, "g", 200, 30)["sample_turns"], 0)

    def test_statistics_handle_zero_and_reject_invalid_durations(self):
        self.assertEqual(stats.summary([0, 2, None, -1, True, float("nan")])["median_seconds"], 1)
        self.assertEqual(stats.summary([])["n"], 0)
        self.assertIsNone(stats.complete_sum(2, [1, None]))
