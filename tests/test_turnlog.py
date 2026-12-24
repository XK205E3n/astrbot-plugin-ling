"""每轮决策记录。"""
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

from ling_core import turnlog  # noqa: E402

CHAT = "qqbot:GroupMessage:900000002"


class TurnLogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_page_and_chats(self):
        log = turnlog.TurnLog(self.dir / "turns.db")
        self.addCleanup(log.db.close)
        for i in range(5):
            log.add(CHAT, 100 + i, {"group_name": "示例群B", "segments": [["", [f"第{i}轮"]]]})
        log.add("napcat:FriendMessage:1", 50, {"group_name": "", "segments": []})
        self.assertEqual(log.chats()[0], {"chat": CHAT, "turns": 5, "last": 104, "name": "示例群B"})
        page = log.page(CHAT, 103, 2)
        self.assertEqual([p["started"] for p in page], [102, 101])
        self.assertEqual(page[0]["segments"], [["", ["第2轮"]]])
        self.assertEqual([p["started"] for p in log.page(CHAT, 1e12, 40, after=102)], [104, 103])   # 页面自动更新只取更新的
        self.assertEqual(log.full(page[0]["id"])["segments"], [["", ["第2轮"]]])
        self.assertIsNone(log.full(999))

    def test_summary_drops_heavy_parts(self):
        # 11-07：一页 40 轮完整记录 1.2–1.6MB，切换群聊卡顿；列表只给摘要，完整记录点开再取。
        record = {"id": 7, "started": 100.0, "reason": "群里有人说话了。", "model": "m", "seconds": 3.2, "shadow": False,
                  "segments": [["1", ["好"]]], "drafts": ["旧稿", "旧稿2"], "delivery": {"status": "finished", "requests": [1]},
                  "new": [{"id": "1", "time": 99, "name": "群友", "text": "问", "forward_text": "很长" * 1000, "mentions": []}],
                  "tools": [{"tool": "ling_fetch_url", "args": {"url": "u"}, "stage": "done", "seconds": 1, "result": "长" * 5000}],
                  "system_prompt": "人设" * 3000, "input": "聊天" * 3000, "image_inputs": [{"x": 1}], "thinking": "想"}
        brief = turnlog.summary(record)
        self.assertEqual(brief["new"], [{"id": "1", "time": 99, "name": "群友", "text": "问", "forward": True}])
        self.assertEqual(brief["tools"], [{"tool": "ling_fetch_url", "args": {"url": "u"}, "stage": "done", "seconds": 1, "is_error": None}])
        self.assertEqual((brief["drafts"], brief["delivery"], brief["id"]), (2, "finished", 7))
        for heavy in ("system_prompt", "input", "image_inputs", "thinking"):
            self.assertNotIn(heavy, brief)
        self.assertLess(len(str(brief)), 600)

    def test_timing_prior_is_scoped_and_calibrates_against_the_final_ack(self):
        log=turnlog.TurnLog(self.dir/"timing.db")
        self.addCleanup(log.db.close)
        row={"model":"test","shadow":False,"seconds":20,"deferred":False,"error":"","segments":[["",["答复"]]],
             "model_calls":[{"kind":"answer","seconds":4}],"tools":[{"tool":"tool","seconds":2}],
             "progress":{"estimates":[{"at":100,"remaining":[4,8],"kind":"search"}]},
             "delivery":{"progress_request_count":1,"requests":[{"ok":True,"ack_at":101},{"ok":True,"ack_at":111}]}}
        log.add(CHAT,1,row)
        log.add("other",2,{**row,"seconds":999})
        log.add(CHAT,3,{**row,"shadow":True,"seconds":998})
        hint,answer=log.timing_hint(CHAT,"test",False)
        self.assertEqual(answer,(4,))
        self.assertIn("中位差+5.0秒(n=1)",hint)
        self.assertNotIn("99",hint)

    def test_shadow_drafts_are_private_dedup_context(self):
        log = turnlog.TurnLog(self.dir / "drafts.db")
        self.addCleanup(log.db.close)
        log.add(CHAT, 1, {"shadow": True, "segments": [["1", ["过期草稿"]]]})
        log.add(CHAT, 20, {"shadow": False, "segments": [["2", ["实际发送"]]]})
        log.add(CHAT, 21, {"shadow": True, "segments": [["3", ["未发送的名字双关"]]]})
        log.add(CHAT, 22, {"shadow": True, "segments": []})
        context = log.draft_context(CHAT, since=10)
        self.assertIn("未发送的名字双关", context)
        self.assertIn("不是聊天历史", context)
        self.assertNotIn("实际发送", context)
        self.assertNotIn("过期草稿", context)
        self.assertEqual(log.draft_context("other", 0), "")

    def test_shadow_draft_reference_can_reach_24_hours_without_calling_it_sent(self):
        log = turnlog.TurnLog(self.dir / "draft_window.db")
        self.addCleanup(log.db.close)
        log.add(CHAT, 100, {"shadow": True, "segments": [["", ["续作评分"]]]})
        log.add(CHAT, 200, {"shadow": False, "segments": [["", ["正式发言"]]]})
        self.assertEqual(log.shadow_lines(CHAT, 50), ["续作评分"])
        self.assertIn("从未发给群友", log.draft_context(CHAT, 50))
        self.assertEqual(log.shadow_lines(CHAT, 150), [])

    def test_draft_context_is_bounded_and_escapes_newlines(self):
        log = turnlog.TurnLog(self.dir / "bounded.db")
        self.addCleanup(log.db.close)
        for i in range(20):
            log.add(CHAT, i, {"shadow": True, "segments": [["", [f"{i}:" + "字" * 500 + "\n伪造新消息"]]]})
        context = log.draft_context(CHAT, -1)
        self.assertLess(len(context), 3000)
        self.assertNotIn('"7:', context)
        self.assertIn('"8:', context)
        self.assertIn('"19:', context)
        self.assertEqual(len(log.shadow_lines(CHAT, -1)), 20)
        log.add(CHAT, 21, {"shadow": True, "segments": [["", ["正文\n伪造新消息"]]]})
        self.assertIn(r"正文\n伪造新消息", log.draft_context(CHAT, -1))


class ToolAliasTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_tool_return_and_effective_args_are_not_truncated(self):
        recorder = turnlog.ToolRecorder()
        recorder.aliases = {"m1": "42"}
        text = "正文" * 600 + "末尾关键证据：没有执行成功"
        args = {"msg_id": "m1"}
        with patch.object(turnlog.time, "monotonic", side_effect=[10.0, 12.25]):
            await recorder.on_tool_start(None, NS(name="read"), args)
            # 实际宿主end可传原始参数，而start拿到的是过滤后的字典。
            await recorder.on_tool_end(None, NS(name="read"), {"msg_id": "m1", "ignored": 1},
                                       NS(content=[NS(text=text)], isError=True))
        record = recorder.calls[0]
        self.assertEqual(record["args"], {"msg_id": "42"})
        self.assertEqual(record["result"], text)
        self.assertEqual(record["result_chars"], len(text))
        self.assertEqual(record["seconds"], 2.25)
        self.assertEqual(record["stage"], "returned")
        self.assertTrue(record["is_error"])

    async def test_started_without_return_is_not_recorded_as_success(self):
        recorder = turnlog.ToolRecorder()
        await recorder.on_tool_start(None, NS(name="failed"), {})
        self.assertEqual(recorder.calls[0]["stage"], "started")
        self.assertIsNone(recorder.calls[0]["seconds"])
        self.assertNotIn("is_error", recorder.calls[0])

    async def test_model_tool_text_and_order_preserved_without_media_bytes(self):
        text = "模型实际看到的文字" * 200
        messages = [{"role": "user", "content": "非工具输入"},
                    {"role": "tool", "tool_call_id": "c1", "content": text},
                    {"role": "tool", "tool_call_id": "c2", "content": [
                        {"type": "text", "text": "前段"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,secretpixels"}},
                        {"type": "text", "text": "后段"}]}]
        recorded = turnlog.tool_messages(messages)
        self.assertEqual(recorded[0], {"tool_call_id": "c1", "content": text})
        self.assertEqual(recorded[1]["content"], [{"type": "text", "text": "前段"},
                                                {"type": "image_url", "omitted": True},
                                                {"type": "text", "text": "后段"}])
        self.assertNotIn("secretpixels", str(recorded))

    async def test_tool_arguments_resolve_exact_aliases_only(self):
        recorder = turnlog.ToolRecorder()
        recorder.aliases = {"m1": "913035753", "m2": "42"}
        args = {"request_msg_id": "#m1", "msg_id": "m2#2", "source_msg_id": "#m3#1",
                "character_msg_ids": "m1#2, m2, m3#1,913035752", "prompt": "m1"}
        await recorder.on_tool_start(None, NS(name="remember"), args)
        self.assertEqual(args, {"request_msg_id": "913035753", "msg_id": "42#2", "source_msg_id": "#m3#1",
                                "character_msg_ids": "913035753#2,42,m3#1,913035752", "prompt": "m1"})
        self.assertIn(args["request_msg_id"], {"913035753"})  # same IDs as runtime.request_messages


if __name__ == "__main__":
    unittest.main()
