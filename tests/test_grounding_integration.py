"""真实 main 的条件事实修正流程；模型与修正均为离线桩。"""
import os
import subprocess
import sys
import unittest
from pathlib import Path


class IsolatedGroundingTests(unittest.TestCase):
    def test_grounding_orchestration_in_clean_subprocess(self):
        env = {**os.environ, "LING_GROUNDING_INTEGRATION_CHILD": "1", "PYTHONUTF8": "1"}
        result = subprocess.run([sys.executable, str(Path(__file__).resolve())],
                                cwd=Path(__file__).resolve().parents[1], env=env,
                                capture_output=True, text=True, encoding="utf-8", timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 8 tests", result.stderr)


if os.environ.get("LING_GROUNDING_INTEGRATION_CHILD"):
    import asyncio
    import tempfile
    import time
    from contextvars import ContextVar
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock, Mock, patch

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
    from ling_core import main, turnlog
    from ling_core.transcript import Msg, Transcript

    class GroundingIntegrationTests(unittest.IsolatedAsyncioTestCase):
        async def asyncSetUp(self):
            folder = tempfile.TemporaryDirectory()
            self.addCleanup(folder.cleanup)
            self.db = Transcript(Path(folder.name) / "transcript.db")
            self.turns = turnlog.TurnLog(Path(folder.name) / "turns.db")
            self.addCleanup(self.db.db.close)
            self.addCleanup(self.turns.db.close)
            self.clock = time.time()
            self.chat_id = "napcat:GroupMessage:grounding-fixture"
            self.bot = main.Main.__new__(main.Main)
            self.bot.tasks = set()
            self.bot.cfg = {"shadow": True, "shadow_groups": ["grounding-fixture"]}
            self.bot.transcript, self.bot.turns = self.db, self.turns
            self.bot._persona = AsyncMock(return_value="测试人格")
            self.bot._provider_id = AsyncMock(return_value="offline")
            self.bot._tools = Mock(return_value=None)
            self.bot._say = AsyncMock()
            self.bot.context = NS()
            self.chat = main.Chat()
            self.chat.event = NS(unified_msg_origin=self.chat_id)
            self.chat.seen_until = self.clock - 10
            self.runtime = NS(context_blocks=[], media={}, log_shadow=Mock(), send=AsyncMock(),
                              request_messages=ContextVar("grounding_requests", default=frozenset()))
            for p in (patch.object(main, "runtime", self.runtime),
                      patch.object(main.time, "time", side_effect=lambda: self.clock)):
                p.start()
                self.addCleanup(p.stop)
            self.message("first", -1, "请接一下这个梗")

        def message(self, mid, offset, text):
            message = Msg(self.chat_id, mid, self.clock + offset, "anonymous", "匿名用户", text,
                          spoken_text=text)
            self.db.add(message)
            return message

        @staticmethod
        def response(text, role="assistant"):
            return NS(role=role, completion_text=text, reasoning_content="offline")

        def repaired(self, text, *, role="assistant"):
            return self.response(text, role), {"fixture_audit": "reviewed"}

        async def run_turn(self, agent, repair):
            with patch.object(main.agent_loop, "run", agent), patch.object(main.grounding, "repair", repair):
                await self.bot._run(self.chat_id, self.chat, "群里刚有了新消息。")
            return self.turns.page(self.chat_id, self.clock + 100, 1)[0]

        async def test_ordinary_response_skips_repair(self):
            agent = AsyncMock(return_value=(self.response("[回 m1] 这个通知挺会算账"), []))
            repair = AsyncMock(side_effect=AssertionError("ordinary response must not be repaired"))
            record = await self.run_turn(agent, repair)
            repair.assert_not_awaited()
            self.assertEqual(record["grounding_checks"], [])
            self.assertEqual(record["segments"], [["first", ["这个通知挺会算账"]]])

        async def test_new_arrival_during_scoped_answer_defers_without_losing_message(self):
            self.message("question", -0.5, "是什么结局？")
            self.message("limit", 0, "我只问猫还活着吗")
            async def generate(**kwargs):
                self.assertIsNone(kwargs["tools"])
                self.assertNotIn("是什么结局", kwargs["prompt"])
                self.clock += 1
                self.message("later", 0, "我已知道了")
                return NS(role="assistant", completion_text="资料没说。", tools_call_name=[])
            self.bot.context.llm_generate = AsyncMock(side_effect=generate)
            agent = AsyncMock(return_value=(self.response("[回 m2]整个结局"), []))
            record = await self.run_turn(agent, AsyncMock())
            self.assertEqual(record["scope_check"]["kind"], "narrow")
            self.assertTrue(record["deferred"])
            self.assertEqual(record["segments"], [])
            self.assertLess(self.chat.seen_until, self.db.find(self.chat_id,"later").time)

        async def test_trigger_repairs_once_and_records_corrected_output_and_audit(self):
            original = "[回 m1] 下好了，进去发现还得自己抽"
            corrected = "[回 m1] 真按这通知去领，怕是还得自己抽"
            agent = AsyncMock(return_value=(self.response(original), []))
            repair = AsyncMock(return_value=self.repaired(corrected))
            record = await self.run_turn(agent, repair)
            repair.assert_awaited_once()
            agent.assert_awaited_once()
            self.assertEqual(repair.call_args.args[-1], original)
            self.assertEqual(record["raw"], corrected)
            self.assertNotIn("下好了", str(record["segments"]))
            self.assertEqual(record["grounding_checks"], [{"fixture_audit": "reviewed"}])

        async def test_valid_completed_or_quoted_repair_output_is_not_repaired_recursively(self):
            for corrected in ("[回 m1] 下载好了，sample-report.pdf。", "[回 m1] 他说‘下好了’，如果真去领怕是还要自己抽"):
                with self.subTest(corrected=corrected):
                    self.clock += 1
                    self.chat.seen_until = self.clock - 10
                    retained = ([{"role": "assistant", "content": None, "tool_calls": [{
                        "id": "fixture-download", "type": "function", "function": {
                            "name": "fixture_download_report", "arguments": "{}"}}]},
                        {"role": "tool", "tool_call_id": "fixture-download",
                         "content": '{"file_name":"sample-report.pdf","state":"completed"}'}]
                        if "sample-report.pdf" in corrected else
                        [{"role": "user", "content": "匿名群友说‘下好了’，是在假设接梗。"}])
                    agent = AsyncMock(return_value=(self.response("[回 m1] 下好了"), retained))
                    repair = AsyncMock(return_value=self.repaired(corrected))
                    record = await self.run_turn(agent, repair)
                    repair.assert_awaited_once()
                    agent.assert_awaited_once()
                    self.assertEqual(record["raw"], corrected)
                    self.assertEqual(repair.call_args.args[3], retained)
                    self.assertEqual(len(record["grounding_checks"]), 1)
                    self.assertTrue(record["segments"])

        async def test_arrival_during_repair_defers_and_leaves_new_message_unseen(self):
            agent = AsyncMock(return_value=(self.response("[回 m1] 装好了"), []))

            async def repair(*args, **kwargs):
                self.clock += 1
                self.message("during-repair", 0, "先别按旧说法回复")
                return self.repaired("[回 m1] 如果真装上，怕是还要自己抽")

            mocked = AsyncMock(side_effect=repair)
            record = await self.run_turn(agent, mocked)
            mocked.assert_awaited_once()
            agent.assert_awaited_once()
            self.assertTrue(record["deferred"])
            self.assertTrue(self.chat.dirty)
            self.assertEqual(record["segments"], [])
            self.assertEqual(record["drafts"], ["[回 m1] 如果真装上，怕是还要自己抽"])
            self.assertLess(self.chat.seen_until, self.db.find(self.chat_id, "during-repair").time)
            self.assertNotIn("during-repair", [m["id"] for m in record["new"]])

        async def test_stale_draft_retries_before_one_repair_with_tools_retained(self):
            retained = [{"role": "assistant", "content": None, "tool_calls": [{"id": "fixture-call"}]},
                        {"role": "tool", "tool_call_id": "fixture-call", "content": "已完成的查询"}]
            calls = []
            repair = AsyncMock(return_value=self.repaired("[回 m2] 真按这通知去领，怕是还要自己抽"))

            async def run(**kwargs):
                calls.append(kwargs)
                repair.assert_not_awaited()
                if len(calls) == 1:
                    self.clock += 1
                    self.message("later", 0, "补充的新问题")
                    return self.response("[回 m1] 下好了"), retained
                self.assertEqual(kwargs["contexts"], retained)
                return self.response("[回 m2] 装好了"), retained

            agent = AsyncMock(side_effect=run)
            record = await self.run_turn(agent, repair)
            self.assertEqual(agent.await_count, 2)
            repair.assert_awaited_once()
            self.assertEqual(repair.call_args.args[3], retained)
            self.assertEqual(record["drafts"], ["[回 m1] 下好了"])
            self.assertEqual(len(record["grounding_checks"]), 1)
            self.assertEqual(record["segments"], [["later", ["真按这通知去领，怕是还要自己抽"]]])

        async def test_repair_error_does_not_fall_back_to_original_response(self):
            agent = AsyncMock(return_value=(self.response("[回 m1] 下好了"), []))
            repair = AsyncMock(return_value=self.repaired("offline repair failed", role="err"))
            token = self.runtime.request_messages.set(frozenset({"outer"}))
            try:
                record = await self.run_turn(agent, repair)
                self.assertEqual(self.runtime.request_messages.get(), frozenset({"outer"}))
            finally:
                self.runtime.request_messages.reset(token)
            repair.assert_awaited_once()
            self.assertEqual(record["segments"], [])
            self.assertEqual(record["raw"], "offline repair failed")
            self.assertTrue(record["error"])
            self.bot._say.assert_not_awaited()

        async def test_cancel_during_repair_restores_outer_request_scope(self):
            agent = AsyncMock(return_value=(self.response("[回 m1] 下好了"), []))
            repair = AsyncMock(side_effect=asyncio.CancelledError())
            token = self.runtime.request_messages.set(frozenset({"outer"}))
            try:
                with self.assertRaises(asyncio.CancelledError):
                    await self.run_turn(agent, repair)
                repair.assert_awaited_once()
                self.assertEqual(self.runtime.request_messages.get(), frozenset({"outer"}))
                self.bot._say.assert_not_awaited()
            finally:
                self.runtime.request_messages.reset(token)

    if __name__ == "__main__":
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(GroundingIntegrationTests)
        if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
            raise SystemExit(1)
elif __name__ == "__main__":
    unittest.main(verbosity=2)
