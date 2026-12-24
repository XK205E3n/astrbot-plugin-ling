"""网页两种模式：静态优先、可选浏览器、失败结束；无网络。"""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from test_draw import stubs
with patch.dict("sys.modules", stubs):
    from ling_core.tools import fetch


class FetchFallbackTests(unittest.IsolatedAsyncioTestCase):
    def http(self, html):
        response = MagicMock()
        response.__aenter__.return_value = response
        response.status = 200
        response.url, response.charset = "https://example.test/", "utf-8"
        response.content.read = AsyncMock(side_effect=[html.encode(), b""])
        session = MagicMock()
        session.__aenter__.return_value = session
        session.get.return_value = response
        return session

    async def test_github_uses_download_mirror_and_never_browser_fallback(self):
        source = "https://raw.githubusercontent.com/example/repo/main/README.md"
        with patch.object(fetch, "runtime", NS(cfg={"browser": {"enabled": True}})), \
             patch.object(fetch, "download", AsyncMock(return_value=b"project description")) as get, \
             patch.object(fetch.browser, "read_page", AsyncMock()) as browser:
            answer = await fetch.FetchTool().call(None, source)
            self.assertIn("project description", answer)
            self.assertIn(source, answer)
            get.assert_awaited_once()
            get.side_effect = TimeoutError()
            self.assertEqual(await fetch.FetchTool().call(None, source), fetch.UNAVAILABLE)
            browser.assert_not_awaited()

    async def test_redirect_to_github_is_routed_through_mirror(self):
        session = self.http("")
        response = session.get.return_value
        response.status = 302
        response.headers = {"Location": "https://raw.githubusercontent.com/example/repo/main/a.py"}
        with patch.object(fetch, "runtime", NS(cfg={})), \
             patch.object(fetch.aiohttp, "ClientSession", return_value=session), \
             patch.object(fetch, "download", AsyncMock(return_value=b"source text")) as get:
            answer = await fetch.FetchTool().call(None, "https://example.test/short")
        self.assertIn("source text", answer)
        session.get.assert_called_once()
        self.assertTrue(get.call_args.args[0].startswith("https://raw.githubusercontent.com/"))

    async def test_static_content_does_not_open_browser(self):
        cfg = NS(cfg={"browser": {"enabled": True}}, chat_of=lambda _: "g")
        with patch.object(fetch, "runtime", cfg), \
             patch.object(fetch.aiohttp, "ClientSession", return_value=self.http("<body>网页正文</body>")), \
             patch.object(fetch.browser, "read_page", AsyncMock()) as browser:
            result = await fetch.FetchTool().call(None, "https://example.test/")
        self.assertIn("网页正文", result)
        browser.assert_not_awaited()

    async def test_disabled_browser_ends_without_asking_group_for_content(self):
        with patch.object(fetch, "runtime", NS(cfg={}, chat_of=lambda _: "g")), \
             patch.object(fetch.aiohttp, "ClientSession", return_value=self.http("<body></body>")), \
             patch.object(fetch.browser, "read_page", AsyncMock()) as browser:
            result = await fetch.FetchTool().call(None, "https://example.test/")
        self.assertEqual(result, fetch.UNAVAILABLE)
        browser.assert_not_awaited()

    async def test_browser_content_is_returned_even_if_article_mentions_login(self):
        cfg = NS(cfg={"browser": {"enabled": True, "cli_path": "cli", "chrome_path": "chrome"}}, chat_of=lambda _: "g")
        with patch.object(fetch, "runtime", cfg), \
             patch.object(fetch.aiohttp, "ClientSession", return_value=self.http("<body></body>")), \
             patch.object(fetch.browser, "read_page", AsyncMock(return_value=("登录技术", "https://example.test/", "这是一篇介绍登录协议的文章。"))):
            result = await fetch.FetchTool().call(None, "https://example.test/")
        self.assertIn("这是一篇介绍登录协议的文章", result)
        self.assertNotEqual(result, fetch.UNAVAILABLE)

    async def test_browser_failure_uses_same_honest_terminal_result(self):
        cfg = NS(cfg={"browser": {"enabled": True, "cli_path": "cli", "chrome_path": "chrome"}}, chat_of=lambda _: "g")
        with patch.object(fetch, "runtime", cfg), \
             patch.object(fetch.aiohttp, "ClientSession", return_value=self.http("<body></body>")), \
             patch.object(fetch.browser, "read_page", AsyncMock(side_effect=RuntimeError("unavailable"))):
            result = await fetch.FetchTool().call(None, "https://example.test/")
        self.assertEqual(result, fetch.UNAVAILABLE)

    async def test_non_web_and_credential_urls_do_not_reach_http_or_browser(self):
        with patch.object(fetch.aiohttp, "ClientSession") as http, \
             patch.object(fetch.browser, "read_page", AsyncMock()) as browser:
            for url in ("file:///etc/passwd", "https://user:pass@example.test/", "https://:pass@example.test/", "http://["):
                self.assertEqual(await fetch.FetchTool().call(None, url), fetch.UNAVAILABLE)
        http.assert_not_called()
        browser.assert_not_awaited()

    async def test_browser_fallback_timeout_returns_unavailable(self):
        import asyncio
        async def slow_page(*args, **kwargs):
            await asyncio.sleep(1.0)
            return ("slow", "https://example.test/", "text")
        cfg = NS(cfg={"browser": {"enabled": True, "cli_path": "cli", "chrome_path": "chrome"}}, chat_of=lambda _: "g")
        with patch.object(fetch, "BROWSER_TIMEOUT", 0.05), \
             patch.object(fetch, "runtime", cfg), \
             patch.object(fetch.aiohttp, "ClientSession", return_value=self.http("<body></body>")), \
             patch.object(fetch.browser, "read_page", side_effect=slow_page):
            result = await fetch.FetchTool().call(None, "https://example.test/")
        self.assertEqual(result, fetch.UNAVAILABLE)
