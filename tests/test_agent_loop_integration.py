"""实际 AstrBot runner 的离线集成测试；子进程隔离其他测试的宿主桩。"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class IsolatedAgentLoopTests(unittest.TestCase):
    def test_actual_sdk_in_clean_subprocess(self):
        env = {**os.environ, "LING_AGENT_LOOP_TEST_CHILD": "1", "PYTHONUTF8": "1"}
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, str(Path(__file__).resolve())], cwd=directory,
                                    env=env, capture_output=True, text=True, encoding="utf-8", timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 16 tests", result.stderr)


if os.environ.get("LING_AGENT_LOOP_TEST_CHILD"):
    import asyncio
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock, patch

    from mcp.types import CallToolResult, TextContent

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
    from ling_core import agent_loop, turnlog
    from astrbot.core.agent.hooks import BaseAgentRunHooks
    from astrbot.core.agent.message import Message, TextPart
    from astrbot.core.agent.tool import FunctionTool, ToolSet
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.provider.entities import LLMResponse
    from astrbot.core.provider.provider import Provider
    from astrbot.core.star.context import Context
    from astrbot.core.tools.computer_tools.util import LocalPermissionPolicy

    def batch():
        return LLMResponse(role="assistant", tools_call_name=["first", "second"],
                           tools_call_args=[{}, {}], tools_call_ids=["call-1", "call-2"])

    def final(text="unsent draft"):
        return LLMResponse(role="assistant", completion_text=text)

    def tool(name):
        return FunctionTool(name=name, description=name, parameters={"type": "object", "properties": {}})

    class FakeProvider(Provider):
        def __init__(self, responses):
            super().__init__({"id": "offline", "type": "offline"}, {})
            self.responses, self.calls = iter(responses), []
            self.entered, self.closed = asyncio.Event(), asyncio.Event()
            self.block = False

        def get_current_key(self):
            return ""

        def set_key(self, key):
            pass

        async def get_models(self):
            return ["offline"]

        async def text_chat(self, **kwargs):
            self.calls.append({**kwargs, "contexts": [m.model_dump() for m in kwargs["contexts"]]})
            if self.block:
                self.entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    self.closed.set()
            return next(self.responses)

    class FakeExecutor:
        def __init__(self):
            self.calls = []
            self.entered, self.closed = asyncio.Event(), asyncio.Event()
            self.block, self.stop = False, None

        async def execute(self, tool, run_context, **kwargs):
            self.calls.append(tool.name)
            if self.block:
                self.entered.set()
                if self.stop:
                    self.stop()
                try:
                    await asyncio.Event().wait()
                finally:
                    await asyncio.sleep(0)
                    self.closed.set()
            yield CallToolResult(content=[TextContent(type="text", text=f"result-{tool.name}")])

    class RunnerIntegrationTests(unittest.IsolatedAsyncioTestCase):
        async def asyncSetUp(self):
            self.provider = FakeProvider([batch(), final()])
            self.executor, self.runners = FakeExecutor(), []
            self.context = Context.__new__(Context)
            self.context.provider_manager = NS(get_provider_by_id=AsyncMock(side_effect=lambda _: self.provider))
            self.event = AstrMessageEvent.__new__(AstrMessageEvent)
            self.event._extras = {}
            self.tools = ToolSet([tool("first"), tool("second")])
            self.callback = AsyncMock()
            self.hooks = BaseAgentRunHooks()
            original = agent_loop._LiveRunner

            def make_runner(callback):
                runner = original(callback)
                self.runners.append(runner)
                return runner

            for target, replacement in (("FunctionToolExecutor", lambda: self.executor), ("_LiveRunner", make_runner)):
                p = patch.object(agent_loop, target, replacement)
                p.start()
                self.addCleanup(p.stop)

        async def run_loop(self, **kwargs):
            return await agent_loop.run(self.context, self.event, "offline", "initial request", "fresh system",
                                        [TextPart(text="extra context")], self.tools, self.hooks,
                                        self.callback, **kwargs)

        async def test_real_executor_delivers_progress_before_the_next_model_call(self):
            from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
            from ling_core import runtime
            from ling_core.tools.progress import ProgressTool, Progress, progress_turn
            from ling_core.transcript import Transcript, Msg
            chat = "napcat:FriendMessage:tester"
            self.event.unified_msg_origin = chat
            self.tools = ToolSet([ProgressTool()])
            self.hooks = turnlog.ToolRecorder()
            self.hooks.aliases = {"m1": "request-id"}
            args = {"request_msg_id": "#m1", "remaining_seconds":[30,60], "text": "先看材料；再算总价；最后核对。"}
            self.provider.responses = iter([LLMResponse(role="assistant", tools_call_name=["ling_progress"],
                tools_call_args=[args], tools_call_ids=["progress-1"]), final("核对完成。")])
            sent = []
            async def capture(chat_id, parts, text, reply_to="", metrics=None, still_needed=None):
                self.assertEqual(chat_id, chat)
                self.assertEqual(len(self.provider.calls), 1)
                sent.append(text)
                return True
            with tempfile.TemporaryDirectory() as directory:
                transcript = Transcript(Path(directory) / "msgs.db")
                transcript.add(Msg(chat, "request-id", 1, "tester", "测试", "核对两份材料"))
                state = Progress(chat)
                t = progress_turn.set(state)
                ids = runtime.request_messages.set(frozenset(["request-id"]))
                try:
                    with patch.object(agent_loop, "FunctionToolExecutor", FunctionToolExecutor), \
                         patch.object(runtime, "transcript", transcript, create=True), \
                         patch.object(runtime, "cfg", {"shadow": False}), patch.object(runtime, "send", capture):
                        response, _ = await self.run_loop()
                finally:
                    progress_turn.reset(t)
                    runtime.request_messages.reset(ids)
                    transcript.db.close()
            self.assertEqual(sent, ["先看材料", "再算总价", "最后核对。"])
            self.assertEqual(response.completion_text, "核对完成。")
            self.assertEqual(state.sent, sent)
            self.assertIn("进度已发", self.hooks.calls[0]["result"])

        async def test_search_waits_for_ack_then_reuses_it_and_returns_results(self):
            from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
            from ling_core import runtime
            from ling_core.tools import search
            from ling_core.tools.progress import Progress, progress_turn
            from ling_core.transcript import Msg
            chat = "napcat:GroupMessage:test"
            self.event.unified_msg_origin = chat
            self.tools = ToolSet([search.SearchTool()])
            self.hooks = turnlog.ToolRecorder()
            self.hooks.aliases = {"m1": "ask"}
            queries = [{"request_msg_id":"#m1","plan":"我去核对两个版本的日期。","remaining_seconds":[20,35],"query":"版本 A"},
                       {"request_msg_id":"m1","plan":"","remaining_seconds":[1,3],"query":"版本 B"}]
            self.provider.responses = iter([LLMResponse(role="assistant", tools_call_name=["ling_web_search"]*2,
                tools_call_args=queries, tools_call_ids=["a","b"]), final("两个日期已经核对。")])
            msg = Msg(chat, "ask", 1, "requester", "测试", "帮我查两个版本")
            entered, ack = asyncio.Event(), asyncio.Event()
            trace = []
            async def send(chat_id, parts, text, reply_to="", metrics=None, still_needed=None):
                self.assertEqual((chat_id,reply_to),(chat,"ask"))
                trace.append(text)
                entered.set()
                await ack.wait()
                trace.append("ack")
                return True
            async def lookup(query):
                trace.append(query)
                return [{"title":query,"url":"https://example.test/source","summary":"资料正文"}]
            state = Progress(chat)
            t, ids = progress_turn.set(state), runtime.request_messages.set(frozenset(["ask"]))
            try:
                with patch.object(agent_loop, "FunctionToolExecutor", FunctionToolExecutor), \
                     patch.object(runtime, "transcript", NS(find=lambda *args: msg,recent=lambda *_:[msg]), create=True), \
                     patch.object(runtime, "cfg", {"shadow":False}), patch.object(runtime,"send",send), \
                     patch.object(search,"search",lookup):
                    task = asyncio.create_task(self.run_loop())
                    await asyncio.wait_for(entered.wait(), 5)
                    self.assertEqual(trace, ["我去核对两个版本的日期。"])
                    ack.set()
                    response,_ = await task
            finally:
                progress_turn.reset(t)
                runtime.request_messages.reset(ids)
            self.assertEqual(trace, ["我去核对两个版本的日期。","ack","版本 A","版本 B"])
            self.assertEqual(response.completion_text,"两个日期已经核对。")
            self.assertEqual(len(self.provider.calls),2)
            self.assertEqual(len([m for m in self.provider.calls[-1]["contexts"] if m["role"]=="tool"]),2)

        async def test_dynamic_delayed_notice_and_quick_completion(self):
            import time
            from ling_core import runtime
            from ling_core.tools.progress import Progress
            from ling_core.transcript import Msg
            from unittest.mock import Mock
            chat = "napcat:GroupMessage:test"
            msg = Msg(chat,"ask",time.time(),"u","群友","查资料")
            arrived = asyncio.Event()
            async def send(_,parts,text,reply_to="",metrics=None,still_needed=None):
                self.assertTrue(still_needed())
                arrived.set()
                return True
            ids = runtime.request_messages.set(frozenset(["ask"]))
            try:
                with patch.object(runtime,"transcript",NS(recent=lambda *_:[msg]),create=True), \
                     patch.object(runtime,"cfg",{"shadow":False,"progress_threshold_seconds":.05}), \
                     patch.object(runtime,"send",send):
                    short = Progress(chat)
                    await short.assess(msg,"我核一下。",[0,.01],"lookup")
                    await short.finish()
                    self.assertFalse(arrived.is_set())
                    long = Progress(chat)
                    await long.assess(msg,"我核一下。",[0,12],"lookup")
                    self.assertFalse(arrived.is_set())
                    await asyncio.wait_for(arrived.wait(),1)
                    await long.finish()
                    self.assertEqual(long.sent,["我核一下。"])
                    empty = Progress(chat)
                    await empty.assess(msg,"",[30,90],"analysis")
                    self.assertFalse(empty.sent)
                    near = Progress(chat)
                    await near.assess(msg,"等一下。",[0,1],"lookup")
                    await near.finish()
                    self.assertFalse(near.sent)
            finally:
                runtime.request_messages.reset(ids)

        async def test_underestimate_uses_remaining_model_time_when_it_is_still_working(self):
            import time
            from ling_core import runtime
            from ling_core.tools.progress import Progress
            from ling_core.transcript import Msg
            chat="napcat:FriendMessage:test";msg=Msg(chat,"ask",time.time(),"u","测试","分析")
            got=asyncio.Event()
            async def send(*args,**kw):
                self.assertTrue(kw["still_needed"]())
                got.set()
                return True
            state=Progress(chat,answer_samples=(4.9,5.1,6.0))
            state.model_since=time.perf_counter()
            with patch.object(runtime,"cfg",{"shadow":False,"progress_threshold_seconds":.03}), \
                 patch.object(runtime,"transcript",NS(recent=lambda *_:[msg]),create=True), \
                 patch.object(runtime,"send",send):
                await state.assess(msg,"我核一下。",[0,.01],"analysis")
                self.assertFalse(got.is_set())
                await asyncio.wait_for(got.wait(),1)
                await state.finish()
                self.assertEqual(state.sent,["我核一下。"])

        async def test_revised_or_queued_notice_is_suppressed_when_result_is_ready(self):
            import time
            from ling_core import runtime
            from ling_core.tools.progress import Progress
            from ling_core.transcript import Msg
            chat="napcat:GroupMessage:test";msg=Msg(chat,"ask",time.time(),"u","测试","比较资料")
            queued,unlock=asyncio.Event(),asyncio.Event()
            delivered=[]
            async def send(_,parts,text,*,reply_to,metrics,still_needed):
                queued.set()
                await unlock.wait()
                if not still_needed():return False
                delivered.append(text)
                return True
            state=Progress(chat,answer_samples=(5,))
            ids=runtime.request_messages.set(frozenset(["ask"]))
            try:
                with patch.object(runtime,"cfg",{"shadow":False,"progress_threshold_seconds":0.02}), \
                     patch.object(runtime,"transcript",NS(recent=lambda *_:[msg]),create=True), \
                     patch.object(runtime,"send",send):
                    await state.assess(msg,"先核资料",[0,12],"lookup")
                    await state.assess(msg,"",[1,2],"lookup")
                    await asyncio.sleep(.04)
                    self.assertFalse(queued.is_set())
                    await state.assess(msg,"要再核一份",[0,14],"lookup")
                    await asyncio.wait_for(queued.wait(),1)
                    done=asyncio.create_task(state.finish())
                    await asyncio.sleep(0)
                    unlock.set()
                    await done
                    self.assertEqual(delivered,[])
            finally:
                runtime.request_messages.reset(ids)

        async def test_short_search_and_failed_notice_do_not_block_work(self):
            import time
            from ling_core import runtime
            from ling_core.tools import search
            from ling_core.tools.progress import Progress, progress_turn
            from ling_core.transcript import Msg
            chat = "napcat:GroupMessage:test"
            self.event.unified_msg_origin = chat
            ctx = NS(context=NS(event=self.event));msg=Msg(chat,"ask",time.time(),"u","群友","查资料")
            state = Progress(chat)
            t, ids = progress_turn.set(state), runtime.request_messages.set(frozenset(["ask"]))
            try:
                with patch.object(runtime,"transcript",NS(find=lambda *args:msg,recent=lambda *_:[msg]),create=True), \
                     patch.object(runtime,"cfg",{"shadow":False}), \
                     patch.object(runtime,"send",AsyncMock(side_effect=RuntimeError("fake failure"))) as send, \
                     patch.object(search,"search",AsyncMock(return_value=[])) as lookup:
                    await search.SearchTool().call(ctx,"资料","ask","稍等",[1,3])
                    send.assert_not_awaited()
                    await search.SearchTool().call(ctx,"资料","ask","我核一下两处资料。",[30,45])
                    self.assertEqual(lookup.await_count,2)
                    self.assertEqual(send.await_count,1)
                    self.assertEqual(state.estimates[-1]["notice"],"RuntimeError")
            finally:
                await state.finish()
                progress_turn.reset(t)
                runtime.request_messages.reset(ids)

        async def test_model_timing_excludes_intervening_tool_time(self):
            clock = [0.0]
            original_chat = self.provider.text_chat
            original_execute = self.executor.execute
            async def respond(**kwargs):
                clock[0] += 2
                return await original_chat(**kwargs)
            async def execute(*args, **kwargs):
                clock[0] += 100
                async for value in original_execute(*args, **kwargs):
                    yield value
            timings = []
            with patch.object(agent_loop, "perf_counter", side_effect=lambda: clock[0]), \
                 patch.object(self.provider, "text_chat", side_effect=respond), \
                 patch.object(self.executor, "execute", side_effect=execute):
                await self.run_loop(model_timings=timings)
            self.assertEqual([r["seconds"] for r in timings], [2, 2])
            self.assertEqual([r["kind"] for r in timings], ["tool_selection", "answer"])

        async def test_inserts_new_message_after_whole_tool_batch(self):
            async def append(run_context):
                self.assertEqual(self.executor.calls, ["first", "second"])
                self.assertEqual([m.role for m in run_context.messages], ["system", "user", "assistant", "tool", "tool"])
                run_context.messages.append(Message(role="user", content="new arrival"))
            self.callback.side_effect = append
            response, retained = await self.run_loop()
            messages = self.provider.calls[1]["contexts"]
            self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant", "tool", "tool", "user"])
            self.assertEqual([m["tool_call_id"] for m in messages[3:5]], ["call-1", "call-2"])
            self.assertEqual([c["id"] for c in messages[2]["tool_calls"]], ["call-1", "call-2"])
            self.assertEqual(response.completion_text, "unsent draft")
            self.assertEqual([m.role for m in retained], ["user", "assistant", "tool", "tool", "user"])
            self.assertIn("extra context", str(messages[1]["content"]))
            self.callback.assert_awaited_once()

        async def test_callback_is_not_called_after_final_completion(self):
            self.provider = FakeProvider([final()])
            response, retained = await self.run_loop()
            self.assertEqual(response.completion_text, "unsent draft")
            self.assertEqual([m.role for m in retained], ["user"])
            self.callback.assert_not_awaited()

        async def test_recorder_with_actual_runner_retains_order_and_model_text(self):
            self.hooks = turnlog.ToolRecorder()
            _, retained = await self.run_loop()
            self.assertEqual([c["tool"] for c in self.hooks.calls], ["first", "second"])
            self.assertEqual([c["stage"] for c in self.hooks.calls], ["returned", "returned"])
            self.assertTrue(all(c["seconds"] >= 0 for c in self.hooks.calls))
            actual = [m for m in self.provider.calls[1]["contexts"] if m["role"] == "tool"]
            self.assertEqual(turnlog.tool_messages(retained),
                             [{"tool_call_id": m["tool_call_id"], "content": m["content"]} for m in actual])

        async def test_host_forces_final_completion_at_step_limit(self):
            response, retained = await self.run_loop(max_steps=1)
            self.assertEqual(response.completion_text, "unsent draft")
            self.assertEqual(len(self.provider.calls), 2)
            self.assertIsNone(self.provider.calls[1]["func_tool"])
            self.assertIn("step budget exhausted", str(self.provider.calls[1]["contexts"][-1]))
            self.assertEqual([m.role for m in retained][1:4], ["assistant", "tool", "tool"])
            self.callback.assert_awaited_once()

        async def test_retry_keeps_actual_tools_and_drops_draft_and_old_system(self):
            _, retained = await self.run_loop()
            self.provider = FakeProvider([final("fresh answer")])
            response, _ = await self.run_loop(contexts=[Message(role="system", content="old system"), *retained])
            messages = self.provider.calls[0]["contexts"]
            self.assertEqual(sum(m["role"] == "system" for m in messages), 1)
            self.assertNotIn("old system", str(messages))
            self.assertNotIn("unsent draft", str(messages))
            self.assertEqual([m["content"] for m in messages if m["role"] == "tool"], ["result-first", "result-second"])
            self.assertEqual(self.executor.calls, ["first", "second"])
            self.assertEqual(response.completion_text, "fresh answer")

        async def test_cancel_during_provider_wait_cleans_provider(self):
            self.provider.block = True
            task = asyncio.create_task(self.run_loop())
            await asyncio.wait_for(self.provider.entered.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(self.provider.closed.is_set())
            self.assertTrue(self.runners[0]._is_stop_requested())
            self.assertEqual(self.executor.calls, [])
            self.callback.assert_not_awaited()

        async def test_cancel_during_tool_closes_executor_and_skips_next_tool(self):
            self.executor.block = True
            task = asyncio.create_task(self.run_loop())
            await asyncio.wait_for(self.executor.entered.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(self.executor.closed.is_set())
            self.assertEqual(self.executor.calls, ["first"])
            self.assertEqual(len(self.provider.calls), 1)
            self.callback.assert_not_awaited()

        async def test_host_stop_does_not_execute_next_tool_or_callback(self):
            self.executor.block = True
            self.executor.stop = lambda: self.runners[0].request_stop()
            response, _ = await asyncio.wait_for(self.run_loop(), 2)
            self.assertEqual(response.completion_text, "Output stopped.")
            self.assertTrue(self.executor.closed.is_set())
            self.assertEqual(self.executor.calls, ["first"])
            self.assertEqual(len(self.provider.calls), 1)
            self.callback.assert_not_awaited()

        async def test_keeps_host_permission_notice_and_overflow_options(self):
            self.provider = FakeProvider([final()])
            self.tools = ToolSet([tool("astrbot_execute_shell"), tool("astrbot_file_read_tool")])
            policy = LocalPermissionPolicy(allow_execution=True, allow_network=False, filesystem_scope="workspace")
            with patch.object(agent_loop, "is_local_runtime", return_value=True), \
                 patch.object(agent_loop, "get_local_permission_policy", return_value=policy):
                await self.run_loop()
            self.assertIn(agent_loop.LOCAL_NETWORK_POLICY_NOTICE, str(self.provider.calls[0]["contexts"][0]))
            self.assertEqual(self.runners[0].read_tool.name, "astrbot_file_read_tool")
            self.assertTrue(self.runners[0].tool_result_overflow_dir)

    if __name__ == "__main__":
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(RunnerIntegrationTests)
        if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
            raise SystemExit(1)
elif __name__ == "__main__":
    unittest.main(verbosity=2)
