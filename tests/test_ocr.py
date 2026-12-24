"""图上文字：读一次存起来，读不了不影响看图，普通图放宽到 2048。"""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

from PIL import Image  # noqa: E402

from ling_core import images, ocr  # noqa: E402


class TextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "abc.png")

    def run_text(self, read, parts=None):
        with patch.object(ocr, "_read", read):
            return asyncio.run(ocr.text(self.path, parts or [self.path]))

    def test_read_once_then_saved(self):
        read = Mock(return_value=["$0.06826", "MTok"])
        self.assertEqual(self.run_text(read), "$0.06826\nMTok")
        self.assertEqual(self.run_text(read), "$0.06826\nMTok")
        self.assertEqual(read.call_count, 1)

    def test_saved_name_does_not_look_like_the_original(self):
        # 收藏工具按 <摘要>.* 找原图，旁边的文字文件不能被找到。
        self.run_text(Mock(return_value=["字"]))
        self.assertEqual(list(Path(self.path).parent.glob("abc.*")), [])

    def test_empty_result_is_saved_too(self):
        read = Mock(return_value=[])
        self.assertEqual(self.run_text(read), "")
        self.run_text(read)
        self.assertEqual(read.call_count, 1)

    def test_overlapping_tiles_do_not_repeat_lines(self):
        read = Mock(side_effect=[["甲", "乙"], ["乙", "丙"]])
        self.assertEqual(self.run_text(read, ["1.jpg", "2.jpg"]), "甲\n乙\n丙")

    def test_failure_is_not_saved(self):
        self.assertEqual(self.run_text(Mock(side_effect=RuntimeError("坏图"))), "")
        self.assertEqual(self.run_text(Mock(return_value=["好了"])), "好了")

    def test_long_text_is_cut(self):
        self.assertEqual(len(self.run_text(Mock(return_value=["字" * 5000]))), ocr.MAX_CHARS)


class LookTests(unittest.TestCase):
    def look(self, layout, words="图上的字"):
        calls = AsyncMock(return_value=NS(role="assistant", completion_text="描述"))
        reader = AsyncMock(return_value=words)
        inputs = {"parts": ["a.jpg", "b.jpg"], "layout": layout, "frame_ms": [0, 100]}
        with patch.multiple(images.runtime, create=True, cfg={"vision_provider_ids": ["v"]}, context=NS(llm_generate=calls)), \
                patch.object(images, "image_inputs", lambda p: inputs), patch.object(images.ocr, "text", reader):
            asyncio.run(images.look("看图", "a.png", "napcat:GroupMessage:1"))
        return calls.await_args.kwargs["prompt"], reader

    def test_still_image_gets_the_text(self):
        prompt, reader = self.look("single")
        self.assertTrue(prompt.startswith("看图"))
        self.assertIn("以这里为准", prompt)
        self.assertTrue(prompt.endswith("图上的字"))
        reader.assert_awaited_once_with("a.png", ["a.png"])

    def test_tall_image_reads_its_tiles(self):
        _, reader = self.look("vertical")
        reader.assert_awaited_once_with("a.png", ["a.jpg", "b.jpg"])

    def test_animation_is_not_read(self):
        prompt, reader = self.look("animation")
        reader.assert_not_awaited()
        self.assertNotIn("以这里为准", prompt)

    def test_no_text_adds_nothing(self):
        prompt, _ = self.look("single", "")
        self.assertEqual(prompt, "看图")


class SizeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "big.png"
        Image.new("RGB", (3000, 1500), "white").save(self.path)

    def test_still_image_keeps_up_to_2048(self):
        with Image.open(images.image_inputs(str(self.path))["parts"][0]) as out:
            self.assertEqual(out.size, (2048, 1024))

    def test_default_copy_stays_at_1024(self):
        # 记图向量的阈值是按 1024 的图定的。
        with Image.open(images.for_llm(str(self.path))) as out:
            self.assertEqual(out.size, (1024, 512))


if __name__ == "__main__":
    unittest.main()
