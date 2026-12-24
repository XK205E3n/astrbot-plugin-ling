"""长内容慢慢看（11-10）：门槛、先说一句在看、她自己说过就不替她说。不联网。"""
import numpy  # noqa: F401  记忆模块要用；必须在 patch.dict(sys.modules) 之前导入，否则恢复时被移除、再也加载不了
import asyncio
import importlib
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from test_draw import runtime, stubs
from ling_core.transcript import Msg

with patch.dict("sys.modules", stubs):
    lw = importlib.import_module("ling_core.longwait")

CHAT = "napcat:FriendMessage:100000002"


def msg(text, mid="1", spoken=None, forward=""):
    return Msg(chat=CHAT, msg_id=mid, time=time.time(), user_id="100000002", name="Dave", text=text, spoken_text=spoken, forward_text=forward)


class LongInputTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sent = []
        async def send(chat, parts, text, reply_to="", **kw):
            self.sent.append((chat, text, reply_to))
            return True
        self.generate = AsyncMock(return_value=NS(role="assistant", completion_text="在看，挺长的，等我一会儿"))
        p = patch.multiple(runtime, create=True, send=AsyncMock(side_effect=send), context=NS(llm_generate=self.generate))
        p.start()
        self.addCleanup(p.stop)
        p = patch.multiple(lw.Comp, create=True, Plain=lambda text: text, Reply=lambda **kw: kw)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(lw.grounding, "check_wording", AsyncMock(side_effect=lambda text, generate: (text, None)))
        p.start()
        self.addCleanup(p.stop)

    def test_threshold_counts_what_she_reads_and_needs_a_provider(self):
        cfg = {"long_input": {"provider_id": "long", "chars": 3000}}
        self.assertTrue(lw.is_long([msg("剧" * 3001)], cfg))
        self.assertFalse(lw.is_long([msg("剧" * 3000)], cfg))
        self.assertTrue(lw.is_long([msg("a" * 2000, "1"), msg("b" * 1001, "2")], cfg))
        self.assertTrue(lw.is_long([msg("[分享合并转发]", spoken="", forward="记录" * 1600)], cfg))
        self.assertFalse(lw.is_long([msg("[图片：很长的说明]" * 500, spoken="")], cfg))   # 图片说明不算
        self.assertFalse(lw.is_long([msg("剧" * 9000)], {}))   # 没配提供商就不分开处理

    async def test_says_she_is_reading_then_reports_until_the_turn_ends(self):
        cfg = {"long_input": {"provider_id": "long", "ack_seconds": 0, "progress_seconds": 0, "progress_max": 2}}
        await lw.watch(CHAT, [msg("短", "1"), msg("剧" * 4300, "2")], "usual", cfg)
        self.assertEqual(self.sent, [(CHAT, "在看，挺长的，等我一会儿", "2")] * 3)
        self.assertEqual({c.kwargs["chat_provider_id"] for c in self.generate.await_args_list}, {"usual"})
        self.assertIn("4301字", self.generate.await_args_list[0].kwargs["prompt"])

    async def test_quiet_when_she_already_told_them_or_nothing_usable(self):
        cfg = {"long_input": {"provider_id": "long", "ack_seconds": 0, "progress_seconds": 0, "progress_max": 1}}
        await lw.watch(CHAT, [msg("剧" * 4300)], "usual", cfg, told=lambda: True)
        self.assertEqual(self.sent, [])
        self.generate.return_value = NS(role="err", completion_text="APITimeoutError")
        await lw.watch(CHAT, [msg("剧" * 4300)], "usual", cfg)
        self.assertEqual(self.sent, [])

    async def test_cancelled_when_the_reply_is_ready(self):
        cfg = {"long_input": {"provider_id": "long", "ack_seconds": 60}}
        task = asyncio.create_task(lw.watch(CHAT, [msg("剧" * 4300)], "usual", cfg))
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
