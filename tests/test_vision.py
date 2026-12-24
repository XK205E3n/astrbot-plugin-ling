"""识图按顺序试：主力出错或空就换后备；图片缓存只留 7 天。"""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

from ling_core import images  # noqa: E402


class PruneTests(unittest.TestCase):
    def test_old_unreferenced_files_go_and_referenced_or_recent_stay(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, now = Path(tmp), 10_000_000.0

            def make(name, days_old):
                path = folder / name
                path.write_bytes(b"x" * 10)
                os.utime(path, (now - days_old * 86400, now - days_old * 86400))
                return path
            make("a.jpg", 8), make("a.llm.jpg", 8), make("c.jpg", 6)
            referenced = make("b.jpg", 30)                     # 记图引用的原图
            self.assertEqual(images.prune(folder, {str(referenced)}, now=now), (2, 20))
            self.assertEqual(sorted(p.name for p in folder.iterdir()), ["b.jpg", "c.jpg"])


class LookTests(unittest.TestCase):
    def test_fallback(self):
        calls = AsyncMock(side_effect=[NS(role="assistant", completion_text="  "), RuntimeError("403"),
                                       NS(role="assistant", completion_text="一只猫")])
        with patch.multiple(images.runtime, create=True, cfg={"vision_provider_ids": ["deepseek", "haiku", "glm"]},
                            context=NS(llm_generate=calls)), patch.object(images, "image_inputs", lambda p: {"parts": [p], "layout": "single"}):
            self.assertEqual(asyncio.run(images.look("看", "a.jpg", "napcat:GroupMessage:1")), "一只猫")
        self.assertEqual([c.kwargs["chat_provider_id"] for c in calls.await_args_list], ["deepseek", "haiku", "glm"])

    def test_tall_screenshot_is_tiled(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as tmp:
            def tiles(w, h):
                path = Path(tmp) / f"{w}x{h}.png"
                Image.new("RGB", (w, h), "white").save(path)
                sizes = []
                for piece in images.pieces(str(path)):
                    with Image.open(piece) as image:
                        sizes.append(image.size)
                return sizes
            got = tiles(960, 6428)                               # 10-27 那张 QQ 聊天长截图的尺寸
            self.assertEqual(len(got), 6)
            self.assertTrue(all(w == 960 for w, _ in got))
            self.assertEqual(len(tiles(1200, 900)), 1)           # 普通图不切
            self.assertLessEqual(len(tiles(1080, 40000)), images.MAX_TILES + 1)


if __name__ == "__main__":
    unittest.main()
