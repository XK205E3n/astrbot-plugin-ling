"""语音转文字：按顺序试，主力失败换后备，都不行返回空。"""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

from ling_core import runtime, voice  # noqa: E402


class VoiceTests(unittest.TestCase):
    def run_with(self, providers, ids):
        runtime.cfg = {"stt_provider_ids": ids}
        runtime.context = NS(get_provider_by_id=providers.get)
        return asyncio.run(voice.transcribe("a.silk"))

    def test_fallback_order(self):
        broken = NS(get_text=AsyncMock(side_effect=RuntimeError("503")))
        backup = NS(get_text=AsyncMock(return_value=" 今晚吃啥 "))
        self.assertEqual(self.run_with({"main": broken, "backup": backup}, ["missing", "main", "backup"]), "今晚吃啥")
        broken.get_text.assert_awaited_once_with("a.silk")

    def test_nothing_configured_or_all_fail(self):
        self.assertEqual(self.run_with({}, []), "")
        empty = NS(get_text=AsyncMock(return_value=""))
        self.assertEqual(self.run_with({"main": empty}, ["main"]), "")


if __name__ == "__main__":
    unittest.main()
