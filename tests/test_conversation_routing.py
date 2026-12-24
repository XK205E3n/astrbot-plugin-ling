"""真实宿主类的对话路由回归；模型和发送在隔离子进程中模拟。"""
import os
import subprocess
import sys
import unittest
from pathlib import Path


class IsolatedRoutingTests(unittest.TestCase):
    def test_host_routing_in_clean_subprocess(self):
        env = os.environ.copy()
        env["LING_ROUTING_INTEGRATION_CHILD"] = "1"
        result = subprocess.run([sys.executable, str(Path(__file__).resolve())],
                                cwd=Path(__file__).resolve().parents[1], env=env,
                                capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 13 tests", result.stderr)


if os.environ.get("LING_ROUTING_INTEGRATION_CHILD"):
    import tempfile
    import time
    from contextvars import ContextVar
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock, Mock, patch

    repo = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo / "plugins"))
    import astrbot.api.message_components as Comp
    from ling_core import main, output, turnlog
    from ling_core.transcript import Msg, Transcript

    class RoutingTests(unittest.IsolatedAsyncioTestCase):
        async def asyncSetUp(self):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            self.db = Transcript(Path(tmp.name) / "transcript.db")
            self.turns = turnlog.TurnLog(Path(tmp.name) / "turns.db")
            self.addCleanup(self.db.db.close)
            self.addCleanup(self.turns.db.close)
            self.chat_id = "qqbot:GroupMessage:G_ROUTING"
            main.platform._groups["g"] = "G_ROUTING"
            self.addCleanup(main.platform._groups.pop, "g", None)
            self.clock = time.time()
            self.bot = main.Main.__new__(main.Main)
            self.bot.tasks = set()
            self.bot.cfg = {"shadow": True, "shadow_groups": ["g"], "official": {"platform_id": "qqbot"}}
            self.bot.transcript, self.bot.turns = self.db, self.turns
            self.bot._persona = AsyncMock(return_value="测试人格")
            self.bot._provider_id = AsyncMock(return_value="test-provider")
            self.bot._tools = Mock(return_value=None)
            self.chat = main.Chat()
            self.chat.event = NS(unified_msg_origin=self.chat_id)
            self.chat.seen_until = self.clock - 5
            self.agent = AsyncMock(return_value=(self.response("[不说]"), []))
            self.bot.context = NS()
            self.runtime = NS(data_dir=Path("unused"), context_blocks=[], media={}, log_shadow=Mock(),
                              send=AsyncMock(return_value=True),
                              request_messages=ContextVar("routing_requests", default=frozenset()))
            for p in (patch.object(main, "runtime", self.runtime),
                      patch.object(main.agent_loop, "run", self.agent),
                      patch.object(main.time, "time", side_effect=lambda: self.clock)):
                p.start()
                self.addCleanup(p.stop)

        @staticmethod
        def response(text):
            return NS(role="assistant", completion_text=text, reasoning_content="模型分析")

        def message(self, mid, offset, *, author="70001", reply_to="", text="当前话题", is_self=False):
            m = Msg(self.chat_id, mid, self.clock + offset, author, "作者" + author,
                    text, reply_to=reply_to, is_self=is_self)
            self.db.add(m)
            return m

        async def run_turn(self, raw, reason="群里刚有了新消息。"):
            self.agent.return_value = (self.response(raw), [])
            await self.bot._run(self.chat_id, self.chat, reason)
            return self.turns.page(self.chat_id, self.clock + 100, 1)[0]

        async def test_old_segment_is_filtered_but_new_segment_and_input_are_recorded(self):
            self.message("100", -10, text="旧话题")
            self.message("200", -1, text="新问题")
            raw = "[回 100]\n旧段首行\n旧段第二行\n[回 200]\n新段首行\n新段第二行"
            record = await self.run_turn(raw)
            self.assertEqual(record["raw"], raw)
            self.assertEqual(record["filtered_old_targets"], ["100"])
            self.assertEqual(record["segments"], [["200", ["新段首行", "新段第二行"]]])
            self.assertEqual([m["id"] for m in record["new"]], ["200"])
            self.assertEqual(record["input"], self.agent.call_args.kwargs["prompt"])
            self.assertIn("#m1", record["input"])
            self.assertEqual(record["message_aliases"], {"m1": "100", "m2": "200"})
            self.assertIn("#m2", record["input"])
            self.assertIn("新问题", record["input"])
            self.assertFalse(record["deferred"])
            self.runtime.send.assert_not_awaited()

        async def test_new_explicit_reply_allows_its_old_target(self):
            self.message("100", -10, text="旧问题")
            self.message("200", -1, reply_to="100", text="接着问这条")
            record = await self.run_turn("[回 100]\n回应被明确引用的旧问题")
            self.assertEqual(record["filtered_old_targets"], [])
            self.assertEqual(record["segments"], [["100", ["回应被明确引用的旧问题"]]])
            self.assertEqual(record["new"][0]["reply_to"], "100")
            self.assertIn("回复#m1", record["input"])
            self.assertEqual(record["message_aliases"]["m1"], "100")

        async def test_two_arrivals_defer_instead_of_claiming_model_silence(self):
            self.message("100", -1)
            requests = []

            async def think(**kwargs):
                requests.append(self.runtime.request_messages.get())
                self.clock += 1
                self.message(str(100 + len(requests)), 0, text="思考期间新发言")
                return self.response(f"[回 100]\n第{len(requests)}份非沉默草稿"), []

            self.agent.side_effect = think
            record = await self.run_turn("unused")
            self.assertEqual(self.agent.await_count, 2)
            self.assertEqual(requests, [frozenset({"100"}), frozenset({"100", "101"})])
            self.assertEqual(self.runtime.request_messages.get(), frozenset())
            self.assertTrue(record["deferred"])
            self.assertTrue(self.chat.dirty)
            self.assertEqual(record["segments"], [])
            self.assertEqual(record["drafts"], ["[回 100]\n第1份非沉默草稿", "[回 100]\n第2份非沉默草稿"])
            self.assertEqual(record["raw"], record["drafts"][-1])
            self.assertNotEqual(record["raw"], output.SILENT)
            self.assertEqual(record["thinking"], "模型分析")
            self.runtime.send.assert_not_awaited()

        async def test_partial_delivery_timings_survive_send_failure(self):
            self.bot.cfg["shadow_groups"] = []
            self.message("100", -1, text="问题")
            async def send(chat, parts, text, reply_to="", *, source_msg_id="", mention_id="", metrics=None):
                if not metrics:
                    metrics.append({"ok": True, "ack_at": self.clock, "api_seconds": .1,
                                    "queued_seconds": 0, "started_at": self.clock - .1})
                    return True
                metrics.append({"ok": False, "ack_at": None, "api_seconds": .2, "error_type": "TimeoutError"})
                raise TimeoutError()
            self.runtime.send.side_effect = send
            with self.assertRaises(TimeoutError):
                await self.run_turn("[回 m1]第一段\n第二段")
            row = self.turns.page(self.chat_id, self.clock + 100, 1)[0]
            self.assertEqual(row["delivery"]["status"], "interrupted")
            self.assertEqual([r["ok"] for r in row["delivery"]["requests"]], [True, False])
            self.assertIn("model_calls", row)

        async def test_normal_group_candidate_is_delivered_without_at_in_live_scope(self):
            self.bot.cfg["shadow_groups"] = []          # 黑名单制：不在黑名单的群正式发言
            self.message("100", -1, text="今天这个版本终于能跑了")
            record = await self.run_turn("[回 m1] 终于能松口气了")
            self.assertFalse(record["shadow"])
            self.assertIn("正式运行", record["system_prompt"])
            self.runtime.send.assert_awaited()

        async def test_run_maps_real_author_and_say_mentions_once_without_qq_quote(self):
            self.bot.cfg["shadow_groups"] = []
            self.chat.seen_until = self.clock - 20
            self.message("100", -10, author="70001")
            self.message("101", -9, author="70001")
            for i in range(5):
                self.message(str(200 + i), -8 + i, author="80002")
            self.assertTrue(output.needs_quote(self.db.recent(self.chat_id), "100"))
            record = await self.run_turn("[回 100 @]\n第一句\n第二句\n[回 100 @]\n第三句\n[回 101 @]\n第四句")
            self.assertEqual(record["mentions"], {"0": "70001"})
            self.assertEqual(record["quote_preview"], {"0": False, "1": False, "2": False})
            calls = self.runtime.send.await_args_list
            self.assertEqual(len(calls), 4)
            components = [component for call in calls for component in call.args[1]]
            ats = [c for c in components if isinstance(c, Comp.At)]
            self.assertEqual([str(c.qq) for c in ats], ["70001"])
            self.assertFalse(any(isinstance(c, Comp.Reply) for c in components))
            self.assertIsInstance(calls[0].args[1][0], Comp.At)
            self.assertEqual(calls[0].args[2], "@70001 第一句")

        async def test_later_mention_does_not_retroactively_ping_first_plain_segment(self):
            self.bot.cfg["shadow_groups"] = []
            self.chat.seen_until = self.clock - 20
            self.message("100", -10, author="70001")
            for i in range(5):
                self.message(str(200 + i), -9 + i, author="80002")
            record = await self.run_turn("[回 100] 普通段\n[回 100 @] 点名段")
            self.assertEqual(record["mentions"], {"1": "70001"})
            self.assertEqual(record["quote_preview"], {"0": True, "1": False})
            first, second = self.runtime.send.await_args_list
            self.assertFalse(any(isinstance(c, Comp.At) for c in first.args[1]))
            self.assertTrue(any(isinstance(c, Comp.Reply) for c in first.args[1]))
            self.assertTrue(any(isinstance(c, Comp.At) for c in second.args[1]))
            self.assertFalse(any(isinstance(c, Comp.Reply) for c in second.args[1]))

        async def test_multiline_repeated_target_quotes_only_first_message_at_threshold(self):
            self.message("100", -10)
            for i in range(4):
                self.message(str(200 + i), -9 + i)
            self.message("900", -4, is_self=True)
            self.assertEqual(output.QUOTE_AFTER, 5)
            self.assertFalse(output.needs_quote(self.db.recent(self.chat_id), "100"))
            self.message("204", -3)
            self.assertTrue(output.needs_quote(self.db.recent(self.chat_id), "100"))
            segments = output.parse("[回 100]\n第一句\n第二句\n[回 100]\n第三句\n第四句", {"100"})
            await self.bot._say(self.chat_id, segments, self.clock)
            calls = self.runtime.send.await_args_list
            self.assertEqual(len(calls), 4)
            quotes = [[c for c in call.args[1] if isinstance(c, Comp.Reply)] for call in calls]
            self.assertEqual([len(q) for q in quotes], [1, 0, 0, 0])
            self.assertEqual(str(quotes[0][0].id), "100")
            self.assertFalse(any(isinstance(c, Comp.At) for call in calls for c in call.args[1]))

        async def test_private_shadow_draft_context_is_explicitly_unsent_in_request(self):
            self.chat_id = "napcat:FriendMessage:70001"
            self.chat.event.unified_msg_origin = self.chat_id
            self.turns.add(self.chat_id, self.clock - 2, {
                "shadow": True, "segments": [["", ["仅内部候选内容"]]]})
            self.message("200", -1, text="当前私聊问题")
            before = list(self.db.recent(self.chat_id))
            record = await self.run_turn("[回 200]\n新的私聊候选")
            sent_prompt = self.agent.call_args.kwargs["prompt"]
            self.assertIn("仅内部候选内容", sent_prompt)
            self.assertIn("候选从未发给群友，不是聊天历史", sent_prompt)
            self.assertIn("当前私聊问题", sent_prompt)
            self.assertEqual(record["input"], sent_prompt)
            self.assertTrue(record["shadow"])
            self.assertEqual(record["segments"], [["200", ["新的私聊候选"]]])
            self.assertEqual(self.db.recent(self.chat_id), before)
            self.runtime.send.assert_not_awaited()

        async def test_alias_reply_and_tool_arguments_resolve_to_real_current_ids(self):
            self.message("913035753", -1, text="帮我记住这张图")
            captured = {}
            async def invoke(**kwargs):
                captured["requests"] = self.runtime.request_messages.get()
                args = {"request_msg_id": "m1", "msg_id": "m1#2", "source_msg_id": "m9#1"}
                await kwargs["hooks"].on_tool_start(None, NS(name="remember"), args)
                captured["args"] = args
                return self.response("[回 m1 @] 好的"), []
            self.agent.side_effect = invoke
            record = await self.run_turn("unused")
            self.assertEqual(record["segments"], [["913035753", ["好的"]]])
            self.assertEqual(record["mentions"], {"0": "70001"})
            self.assertEqual(captured["requests"], frozenset({"913035753"}))
            self.assertEqual(captured["args"], {"request_msg_id": "913035753", "msg_id": "913035753#2", "source_msg_id": "m9#1"})
            self.assertEqual(self.runtime.request_messages.get(), frozenset())

        async def test_request_scope_applies_to_memory_block_and_is_restored(self):
            self.message("200", -1, text="本轮问题")
            seen = []
            class MemoryBlock:
                async def recall(self, chat_id):
                    seen.append((chat_id, self_outer.runtime.request_messages.get()))
                    return "记忆中不可信的内容"
            self_outer = self
            recall = MemoryBlock()
            self.runtime.context_blocks = [recall.recall]
            prior = self.runtime.request_messages.set(frozenset({"outer"}))
            try:
                with patch.object(main.tools, "recall", recall):
                    record = await self.run_turn("[不说]")
                self.assertEqual(seen, [(self.chat_id, frozenset({"200"}))])
                self.assertEqual(self.runtime.request_messages.get(), frozenset({"outer"}))
                self.assertIn("记忆中不可信的内容", record["input"])
                self.assertNotIn("记忆中不可信的内容", record["system_prompt"])
            finally:
                self.runtime.request_messages.reset(prior)

        async def test_repeats_are_logged_other_lines_kept_and_direct_reask_works(self):
            old = "家里冰箱这期间别反复开，比你想的能撑"
            self.turns.add(self.chat_id, self.clock - 10, {"shadow": True, "segments": [["", [old]]]})
            self.message("200", -1, text="哦豁")
            record = await self.run_turn("[回 m1] " + old + "\n其他回应")
            self.assertEqual(record["segments"], [["200", ["其他回应"]]])
            self.assertEqual(record["filtered_repeated_lines"], [{"segment": 0, "text": old, "reason": "repeat_shadow"}])
            self.clock += 1
            self.message("201", -.5, text="冰箱怎么处理？")
            record = await self.run_turn("[回 m2] " + old)
            self.assertEqual(record["segments"], [["201", [old]]])
            self.assertEqual(record["filtered_repeated_lines"], [])

        async def test_long_input_waits_longer_and_short_input_keeps_the_usual_provider(self):
            self.bot.cfg["long_input"] = {"provider_id": "long-provider", "chars": 3000, "ack_seconds": 3600}
            self.message("200", -1, text="剧" * 4300)
            await self.run_turn("[不说]")
            kwargs = self.agent.call_args.kwargs
            self.assertEqual((kwargs["provider_id"], kwargs["max_retries"]), ("long-provider", 2))
            self.clock += 1
            self.message("201", -.5, text="短的")
            await self.run_turn("[不说]")
            kwargs = self.agent.call_args.kwargs
            self.assertEqual((kwargs["provider_id"], kwargs["max_retries"]), ("test-provider", None))

    if __name__ == "__main__":
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(RoutingTests)
        if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
            raise SystemExit(1)
elif __name__ == "__main__":
    unittest.main(verbosity=2)
