"""发送回执与影子候选分离，不启动宿主。"""
import importlib.util
import io
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from ling_core.transcript import Msg, Transcript

spec = importlib.util.spec_from_file_location("ling_core.runtime_test", Path(__file__).resolve().parents[1] / "plugins/ling_core/runtime.py")
rt = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {"astrbot.core.message.message_event_result": NS(MessageChain=lambda parts: parts)}):
    spec.loader.exec_module(rt)


class SendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rt.transcript = Transcript(Path(tmp.name) / "chat.db")
        self.addCleanup(rt.transcript.db.close)
        rt.context = NS(send_message=AsyncMock(return_value=True))
        rt._shadow_log = io.StringIO()
        rt.cfg = {"shadow": True, "send_interval_seconds": 0}
        rt._send_lock, rt._last_send = asyncio.Lock(), None

    async def test_concurrent_chats_share_half_second_gap(self):
        rt.cfg.update(shadow=False, send_interval_seconds=0.5)
        clock = [100.0]
        starts, samples = [], []
        original_sleep = asyncio.sleep
        async def sleep(delay):
            clock[0] += delay
            await original_sleep(0)
        async def send(*args):
            starts.append(clock[0])
            return True
        rt.context.send_message = AsyncMock(side_effect=send)
        with patch.object(rt.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(rt.asyncio, "sleep", side_effect=sleep):
            await asyncio.gather(*(rt.send(chat, ["正文"], "正文", metrics=samples) for chat in ("a", "b", "a")))
        self.assertEqual(starts, [100, 100.5, 101])
        self.assertEqual([x["gap_after_previous_request_seconds"] for x in samples], [None, .5, .5])
        self.assertTrue(all(x["ok"] for x in samples))

    async def test_recall_while_send_is_queued_blocks_dispatch(self):
        from ling_core.transcript import TurnSources, turn_sources
        rt.cfg["shadow"] = False
        guard = TurnSources()
        token = turn_sources.set(guard)
        try:
            async with rt._send_lock:
                task = asyncio.create_task(rt.send("chat", ["旧图"], "旧图"))
                await asyncio.sleep(0)
                guard.withdrawn.add("old")
            self.assertFalse(await task)
            rt.context.send_message.assert_not_awaited()
        finally:
            turn_sources.reset(token)

    async def test_failed_send_is_logged_and_delays_next_attempt(self):
        rt.cfg.update(shadow=False, send_interval_seconds=.5)
        clock, samples = [100.0], []
        original_sleep = asyncio.sleep
        async def sleep(delay):
            clock[0] += delay
            await original_sleep(0)
        rt.context.send_message.side_effect = [TimeoutError(), True]
        with patch.object(rt.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(rt.asyncio, "sleep", side_effect=sleep):
            with self.assertRaises(TimeoutError):
                await rt.send("g", [], "第一条", metrics=samples)
            await rt.send("g", [], "第二条", metrics=samples)
        self.assertEqual(samples[0]["error_type"], "TimeoutError")
        self.assertFalse(samples[0]["ok"])
        self.assertEqual(samples[1]["gap_after_previous_request_seconds"], .5)
        self.assertEqual(len(rt.transcript.recent("g")), 1)

    async def test_shadow_is_only_a_log(self):
        self.assertFalse(await rt.send("g", ["候选"], "候选"))
        rt.context.send_message.assert_not_awaited()
        self.assertEqual(rt.transcript.recent("g"), [])
        self.assertEqual(json.loads(rt._shadow_log.getvalue())["send"], "候选")

    async def test_official_send_that_cannot_go_out_is_not_recorded_as_spoken(self):
        # 群主没开主动发言、又没有可挂的来信：官方接口发不出去，这句话不能记成她说过的。
        chat = "qqbot:GroupMessage:G1"
        rt.cfg.update(shadow=False, send_interval_seconds=0, official={"platform_id": "qqbot"}, shadow_groups=[])
        rt.platform._groups["900000003"] = "G1"
        self.addCleanup(rt.platform._groups.pop, "900000003", None)
        samples = []
        with patch.object(rt.platform, "send", AsyncMock(return_value=None)) as official_send:
            self.assertFalse(await rt.send(chat, [NS()], "没人说话时想插一句", metrics=samples))
        official_send.assert_awaited_once()
        self.assertEqual((samples[0]["ok"], samples[0]["error_type"]), (False, "ProactiveBlocked"))
        self.assertEqual(rt.transcript.recent(chat), [])
        with patch.object(rt.platform, "send", AsyncMock(return_value={"id": "ROBOT1.0_x"})):
            self.assertTrue(await rt.send(chat, [NS()], "挂着来信回复"))
        self.assertEqual(rt.transcript.recent(chat)[-1].text, "挂着来信回复")

    async def test_group_blacklist_and_private_shadow(self):
        # 管理员 11-07 把正式群白名单改成黑名单：黑名单以外的群都正式发言，私聊看影子开关。
        rt.cfg.update(shadow_groups=["900000004"], official={"platform_id": "qqbot"}, shadow=True)
        rt.platform._groups.update({"900000002": "G1", "900000001": "G2", "900000003": "G3", "900000004": "G4"})
        self.addCleanup(rt.platform._groups.clear)
        with patch.object(rt.platform, "send", AsyncMock(return_value={"id": "ROBOT1.0_x"})) as official_send:
            for ident in ("G1", "G2", "G3"):
                chat = "qqbot:GroupMessage:" + ident
                self.assertTrue(await rt.send(chat, ["正常回复"], "正常回复"))
                self.assertFalse(rt.transcript.recent(chat)[-1].shadow)
            for chat in ("qqbot:GroupMessage:G4", "qqbot:FriendMessage:U1", "other:GroupMessage:900000002"):
                self.assertFalse(await rt.send(chat, ["影子"], "影子"))
                self.assertEqual(rt.transcript.recent(chat), [])
            self.assertEqual(official_send.await_count, 3)
            rt.cfg["shadow_groups"] = ["900000002"]
            self.assertFalse(await rt.send("qqbot:GroupMessage:G1", [], "拉黑后不发"))

    async def test_only_the_message_that_shows_a_quote_carries_the_reference(self):
        # 一轮里连发几条时只有第一条显示引用；后面的也带着 source_msg_id（只用来记回应的是哪条），不能带上引用。
        chat = "qqbot:GroupMessage:G1"
        rt.cfg.update(shadow=False, send_interval_seconds=0, official={"platform_id": "qqbot"}, shadow_groups=[])

        class Reply:
            pass

        class Plain:
            def __init__(self, text):
                self.text = text

        rt.platform._groups["900000003"] = "G1"
        self.addCleanup(rt.platform._groups.pop, "900000003", None)
        rt.transcript.add(Msg(chat=chat, msg_id="ROBOT1.0_user1", time=1.0, user_id="U1", name="管理员", text="在吗", ref_idx="REFIDX_u1"))
        with patch.object(rt.platform, "send", AsyncMock(return_value={"id": "ROBOT1.0_self"})) as official_send:
            await rt.send(chat, [Reply(), Plain("第一句，带引用")], "第一句", reply_to="ROBOT1.0_user1", source_msg_id="ROBOT1.0_user1")
            await rt.send(chat, [Plain("第二句，不显示引用")], "第二句", reply_to="", source_msg_id="ROBOT1.0_user1")
            await rt.send(chat, [Plain("回应目标已太旧，本条不显示引用")], "第三句", reply_to="ROBOT1.0_user1", source_msg_id="ROBOT1.0_user1")
        self.assertEqual([c.kwargs["reply_ref"] for c in official_send.await_args_list], ["REFIDX_u1", "", ""])

    async def test_failed_route_does_not_create_shared_history(self):
        rt.cfg["shadow"] = False
        rt.context.send_message.return_value = False
        with self.assertRaises(RuntimeError):
            await rt.send("g", ["正文"], "正文")
        self.assertEqual(rt.transcript.recent("g"), [])
        rt.context.send_message.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await rt.send("g", ["正文"], "正文")
        self.assertEqual(rt.transcript.recent("g"), [])

    async def test_sent_text_becomes_shared_history(self):
        rt.cfg["shadow"] = False
        self.assertTrue(await rt.send("g", ["正文"], "正文", reply_to="123"))
        message = rt.transcript.recent("g")[0]
        self.assertEqual((message.text, message.reply_to, message.shadow), ("正文", "123", False))

    async def test_sent_pictures_keep_their_files(self):
        class Image:
            def __init__(self, path):
                self.path = path
        rt.cfg["shadow"] = False
        self.assertTrue(await rt.send("g", ["@1 ", Image("/x/a.png"), Image("")], "[图片：翎生成的 鲸鱼]"))
        self.assertEqual(rt.transcript.recent("g")[-1].sent_files, ["/x/a.png"])
