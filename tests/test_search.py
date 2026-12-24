"""上网搜结果给模型的样子。"""
import unittest

from test_draw import search

render = search.render


class SearchTests(unittest.TestCase):
    def test_render(self):
        out = render([{"title": "PHP 高危漏洞", "url": "https://www.cert.org.cn/a", "site_name": None,
                       "date": "2026-10-21T08:00:00Z", "summary": "两个远程代码执行漏洞", "snippet": ""}])
        self.assertIn("PHP 高危漏洞（www.cert.org.cn，2026-10-21）两个远程代码执行漏洞", out)
        self.assertIn("来源：https://www.cert.org.cn/a", out)
        self.assertIn("没搜到", render([]))

    def test_distinct_source_urls_survive_summary_limit_and_missing_date(self):
        rows = [{"title": "同一标题", "site_name": "站点", "url": f"https://example.org/{i}?v=1",
                 "summary": "摘要" * 500} for i in (1, 2)]
        out = render(rows)
        for row in rows:
            self.assertIn(row["url"], out)
        self.assertNotIn("摘要" * 201, out)


if __name__ == "__main__":
    unittest.main()
