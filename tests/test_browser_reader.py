"""Browser reader tests use a mocked CLI process and never open a real browser."""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from ling_core import browser


class BrowserReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_sparse_page_uses_screenshot_and_always_closes_session(self):
        calls = []

        async def create(*argv, **kwargs):
            calls.append(argv)
            output = {"title": b"A title", "url": b"https://example.test/final", "text": b"short"}.get(argv[-2], b"")
            if argv[-2:] == ("get", "title"):
                output = b"A title"
            elif argv[-2:] == ("get", "url"):
                output = b"https://example.test/final"
            elif argv[-3:] == ("get", "text", "body"):
                output = b"short"
            return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(output, b"")),
                                   kill=lambda: None, wait=AsyncMock())

        describe = AsyncMock(return_value="可见标题和页面用途")
        with patch.object(browser.asyncio, "create_subprocess_exec", side_effect=create):
            title, url, text = await browser.read_page("https://example.test", "browser", "chrome", describe)
        self.assertEqual((title, url), ("A title", "https://example.test/final"))
        self.assertIn("可见标题", text)
        self.assertEqual(calls[-1][-1], "close")
        self.assertIn("--no-webmcp", calls[0])
        self.assertIn("--no-auto-dialog", calls[0])
        self.assertEqual(len({calls[0][calls[0].index("--session") + 1],
                              calls[0][calls[0].index("--namespace") + 1]}), 1)
        describe.assert_awaited_once()

    async def test_text_page_skips_screenshot(self):
        calls = []

        async def create(*argv, **kwargs):
            calls.append(argv)
            output = b""
            if argv[-2:] == ("get", "title"):
                output = b"Title"
            elif argv[-2:] == ("get", "url"):
                output = b"https://example.test"
            elif argv[-3:] == ("get", "text", "body"):
                output = b"page text " * 30
            return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(output, b"")),
                                   kill=lambda: None, wait=AsyncMock())

        describe = AsyncMock()
        with patch.object(browser.asyncio, "create_subprocess_exec", side_effect=create):
            await browser.read_page("https://example.test", "browser", "chrome", describe)
        self.assertFalse(any("screenshot" in call for call in calls))
        describe.assert_not_awaited()

    async def test_failed_open_still_closes(self):
        calls = []
        async def create(*argv, **kwargs):
            calls.append(argv)
            code = 1 if "open" in argv else 0
            return SimpleNamespace(returncode=code, communicate=AsyncMock(return_value=(b"", b"failed")),
                                   kill=lambda: None, wait=AsyncMock())
        with patch.object(browser.asyncio, "create_subprocess_exec", side_effect=create):
            with self.assertRaises(RuntimeError):
                await browser.read_page("https://example.test", "browser", "chrome", AsyncMock())
        self.assertEqual(calls[-1][-1], "close")

    async def test_local_files_and_embedded_credentials_are_not_browser_targets(self):
        with patch.object(browser.asyncio, "create_subprocess_exec") as spawn:
            for url in ["file:///etc/passwd", "https://user:password@example.test/"]:
                with self.assertRaises(ValueError):
                    await browser.read_page(url, "browser", "chrome", AsyncMock())
            spawn.assert_not_called()

    async def test_cancellation_stops_cli_before_closing_owned_session(self):
        entered, blocker = asyncio.Event(), asyncio.Event()
        calls = []
        from unittest.mock import Mock
        opening = SimpleNamespace(returncode=None, kill=Mock(), wait=AsyncMock())
        async def communicate():
            entered.set()
            await blocker.wait()
        opening.communicate = communicate
        async def create(*argv, **kwargs):
            calls.append(argv)
            if "open" in argv:
                return opening
            return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
        with patch.object(browser.asyncio, "create_subprocess_exec", side_effect=create):
            task = asyncio.create_task(browser.read_page("https://example.test/", "browser", "chrome", AsyncMock()))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        opening.kill.assert_called_once()
        opening.wait.assert_awaited_once()
        self.assertEqual(calls[-1][-1], "close")


if __name__ == "__main__":
    unittest.main()
