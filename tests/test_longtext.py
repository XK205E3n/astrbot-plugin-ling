"""长回复转图片：什么时候转、哪些内容留作文字。真正的字体只有服务器上有，这里换成默认字体。"""
import asyncio
import importlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from PIL import Image, ImageFont

longtext = importlib.import_module("ling_core.longtext")
output = importlib.import_module("ling_core.output")


class FoldTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "long"
        p = patch.object(longtext, "_font", lambda size, index: ImageFont.load_default(size))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(longtext._ready.clear)

    def fold(self, lines, target="m1"):
        return longtext.fold([(target, lines)], self.folder)[0]

    def marker(self, lines):
        return next(output.media(line)[1] for line in lines if output.media(line))

    def test_short_replies_are_left_alone(self):
        lines = ["一", "二", "三", "四", "五"]
        self.assertEqual(self.fold(lines), ("m1", lines))
        self.assertEqual(list(self.folder.glob("*.png")), [])

    def test_more_than_five_lines_keeps_first_line_as_text(self):
        target, lines = self.fold([f"第{i}行" for i in range(6)])
        self.assertEqual(target, "m1")
        self.assertEqual(lines[0], "第0行")
        self.assertEqual(output.media(lines[1])[0], "long")
        self.assertEqual(lines[2], "第5行")                 # 第一句、图片、结尾句
        self.assertEqual(len(lines), 3)
        self.assertTrue((self.folder / f"{self.marker(lines)}.png").exists())

    def test_more_than_300_chars_folds_even_on_few_lines(self):
        _, lines = self.fold(["短的开头", "字" * 301])
        self.assertEqual(lines[0], "短的开头")
        self.assertEqual(len(lines), 2)

    def test_long_first_line_only_keeps_its_first_sentence(self):
        _, lines = self.fold(["这是第一句。" + "后面还有很多内容" * 50])
        self.assertEqual(lines[0], "这是第一句。")

    def test_links_are_also_sent_as_text_and_only_a_few(self):
        urls = [f"https://example.com/{i}" for i in range(5)]
        _, lines = self.fold(["开头", *[f"看这个 {u}，不错" for u in urls], "结尾"])
        self.assertEqual(lines[2:-1], urls[:3])
        self.assertEqual(lines[-1], "结尾")

    def test_long_last_line_is_content_and_stays_in_the_image(self):
        _, lines = self.fold(["开头", *[f"第{i}行" for i in range(5)], "很长的最后一行" * 12])
        self.assertEqual(output.media(lines[-1])[0], "long")

    def test_code_at_the_end_is_not_taken_as_a_closing_sentence(self):
        _, lines = self.fold(["开头", *[f"第{i}行" for i in range(5)], "```", "print(1)", "```"])
        self.assertEqual(output.media(lines[-1])[0], "long")
        _, lines = self.fold(["开头", *[f"第{i}行" for i in range(5)], "```", "没有收尾的代码"])
        self.assertEqual(output.media(lines[-1])[0], "long")

    def test_addresses_inside_code_are_not_sent_as_links(self):
        _, lines = self.fold(["开头", "```", 'url = "https://example.com/a.zip"', *[f"x{i}" for i in range(5)], "```", "项目在 https://example.com/real ，看看"])
        self.assertEqual(lines[2:], ["项目在 https://example.com/real ，看看"])   # 结尾句本来就是文字，链接不用再发一遍

    def test_media_lines_stay_after_the_image(self):
        _, lines = self.fold(["开头", "[图 sandbox:abc]", *[f"第{i}行" for i in range(6)]])
        self.assertEqual(lines[-2:], ["[图 sandbox:abc]", "第5行"])
        self.assertEqual(sum(bool(output.media(l)) for l in lines), 2)

    def test_reply_starting_with_code_has_no_text_head(self):
        _, lines = self.fold(["```", *[f"x = {i}" for i in range(6)], "```"])
        self.assertEqual(output.media(lines[0])[0], "long")

    def test_each_segment_is_judged_on_its_own(self):
        result = longtext.fold([("m1", ["短"]), ("m2", [f"行{i}" for i in range(7)])], self.folder)
        self.assertEqual(result[0], ("m1", ["短"]))
        self.assertEqual(len(result[1][1]), 3)

    def test_the_transcript_keeps_the_full_text(self):
        source = [f"第{i}行" for i in range(6)]
        _, lines = self.fold(source)
        found = asyncio.run(longtext.resolve("chat", self.marker(lines)))
        self.assertEqual(found[1], "\n".join(source[1:-1]))
        self.assertIsNone(asyncio.run(longtext.resolve("chat", "not-a-real-one")))

    def test_rendered_image_grows_with_text_and_keeps_its_width(self):
        small, big = self.folder.parent / "s.png", self.folder.parent / "b.png"
        longtext.render(["一行"], small)
        longtext.render(["一段很长的话" * 40, "```", "print(1)", "```", "**粗体** 不留星号"], big)
        with Image.open(small) as a, Image.open(big) as b:
            self.assertEqual((a.width, b.width), (longtext.WIDTH, longtext.WIDTH))
            self.assertGreater(b.height, a.height * 3)

    def test_very_long_unbroken_text_wraps_inside_the_image(self):
        font = ImageFont.load_default(38)
        rows = longtext._wrap("a" * 500, font, 400)
        self.assertGreater(len(rows), 5)
        self.assertTrue(all(font.getlength(r) <= 400 for r in rows))

    def test_old_pictures_are_removed(self):
        self.folder.mkdir(parents=True)
        old = self.folder / "old.png"
        old.write_bytes(b"x")
        import os
        os.utime(old, (1, 1))
        longtext.fold([("", ["短"])], self.folder)
        self.assertFalse(old.exists())


if __name__ == "__main__":
    unittest.main()
