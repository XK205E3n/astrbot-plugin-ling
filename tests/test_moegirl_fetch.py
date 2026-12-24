"""页面提取、视频编号和候选选择；不起宿主、不联网。"""
import unittest
from unittest.mock import patch

from test_draw import stubs

with patch.dict("sys.modules", stubs):
    from ling_core.tools.fetch import extract_page, parse_bvid
    from ling_core.tools.moegirl import extract_summary, page_url, select_candidates


class FetchTests(unittest.TestCase):
    def test_article_and_title(self):
        title, text = extract_page("""<html><head><title> 测试  页面 </title></head><body>
            <nav>导航</nav><div>侧栏</div><article><h1>正文</h1><p> 第一段  内容 </p>
            <script>广告()</script><style>.x{}</style><footer>版权</footer></article></body></html>""")
        self.assertEqual(title, "测试 页面")
        self.assertEqual(text, "正文 第一段 内容")

    def test_main_body_and_no_title(self):
        self.assertEqual(extract_page("<body>外面<main>里面</main></body>"), ("", "里面"))
        self.assertEqual(extract_page("<body>正文<nav>导航</nav></body>"), ("", "正文"))
        self.assertEqual(extract_page("<p>片段</p>"), ("", "片段"))

    def test_body_limit(self):
        self.assertEqual(len(extract_page("<article>" + "字" * 4000 + "</article>")[1]), 3000)

    def test_bvid(self):
        for url in ("https://www.bilibili.com/video/BV1xx411c7mD/",
                    "https://bilibili.com/video/BV1xx411c7mD?p=2",
                    "https://m.bilibili.com/video/BV1xx411c7mD?share_source=copy_web"):
            self.assertEqual(parse_bvid(url), "BV1xx411c7mD")
        for url in ("https://b23.tv/abc", "https://bilibili.com/video/av123",
                    "https://example.com/video/BV1xx411c7mD",
                    "https://bilibili.com.evil.test/video/BV1xx411c7mD",
                    "https://www.bilibili.com/video/BV1xx411c7mDextra"):
            self.assertIsNone(parse_bvid(url))


class MoegirlTests(unittest.TestCase):
    def test_exact_beats_first_candidate(self):
        pages = [{"title": "初音未来/歌曲"}, {"title": "初音未来"}]
        exact, candidates = select_candidates("初音未来", pages)
        self.assertEqual(exact, pages[1])
        self.assertEqual(candidates, pages)

    def test_ambiguous_single_and_empty(self):
        self.assertEqual(select_candidates("初音", [{"title": "初音未来"}])[0], None)
        self.assertEqual(select_candidates("不存在", []), (None, []))

    def test_five_candidates_and_exact_before_cutoff(self):
        pages = [{"title": str(i)} for i in range(8)]
        exact, candidates = select_candidates("7", pages)
        self.assertEqual(exact, pages[7])
        self.assertEqual(candidates, pages[:5])

    def test_intro_and_basic_info_without_later_sections(self):
        text = extract_summary("""<div class="mw-parser-output"><table class="infobox">
            <tr><th>姓名</th><td>初音未来</td></tr></table><p>第一段。</p><p>第二段。</p>
            <div class="navbox">导航</div><h2>经历</h2><p>后续内容</p></div>""")
        self.assertEqual(text, "第一段。\n第二段。\n姓名 初音未来")

    def test_summary_limit_keeps_infobox(self):
        html = '<div class="mw-parser-output"><table class="infotemplate"><tr><td>基本信息</td></tr></table>'
        text = extract_summary(html + "<p>" + "字" * 2000 + "</p></div>")
        self.assertEqual(len(text), 1500)
        self.assertTrue(text.endswith("基本信息"))
        self.assertEqual(extract_summary("<p>只有简介</p>"), "只有简介")

    def test_page_url_quotes_title(self):
        self.assertEqual(page_url("A B/C?#"), "https://zh.moegirl.org.cn/A_B/C%3F%23")


if __name__ == "__main__":
    unittest.main()
