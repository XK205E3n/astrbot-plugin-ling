"""定向草稿校对；隔离宿主类型，所有模型调用均为离线桩。"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class IsolatedGroundingTests(unittest.TestCase):
    def test_grounding_with_actual_sdk_in_clean_subprocess(self):
        env = {**os.environ, "LING_GROUNDING_TEST_CHILD": "1", "PYTHONUTF8": "1"}
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, str(Path(__file__).resolve())], cwd=directory,
                                    env=env, capture_output=True, text=True, encoding="utf-8", timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 12 tests", result.stderr)


if os.environ.get("LING_GROUNDING_TEST_CHILD"):
    import asyncio
    import json
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock

    from astrbot.core.agent.message import Message
    from astrbot.core.provider.entities import LLMResponse
    from astrbot.core.provider.provider import Provider
    from astrbot.core.star.context import Context

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
    from ling_core import grounding

    class FakeProvider(Provider):
        def __init__(self):
            super().__init__({"id": "same-provider", "type": "offline"}, {})
            self.calls = []

        def get_current_key(self):
            return ""

        def set_key(self, key):
            pass

        async def get_models(self):
            return ["offline"]

        async def text_chat(self, **kwargs):
            self.calls.append(kwargs)
            return LLMResponse(role="assistant", completion_text="unexpected tool request", tools_call_name=["must_not_execute"],
                               tools_call_args=[{}], tools_call_ids=["do-not-run"])

    class GroundingTests(unittest.IsolatedAsyncioTestCase):
        def setUp(self):
            self.draft = "[回 m2] 下好了，自选五星没找着，先弹了个首充双倍"
            self.contexts = [
                Message(role="user", content="这是当前问题"),
                Message(role="assistant", tool_calls=[{"id": "call-1", "type": "function",
                        "function": {"name": "download_file", "arguments": "{}"}}]),
                Message(role="tool", tool_call_id="call-1", content="文件下载完成；尚未安装。"),
            ]
            self.corrected = LLMResponse(role="assistant", completion_text="[false]")
            self.llm = AsyncMock(return_value=self.corrected)
            self.context = NS(llm_generate=self.llm)

        async def repair(self):
            return await grounding.repair(self.context, "same-provider", "same-system", self.contexts, self.draft)

        def test_completion_shapes_trigger_review_without_judging_content(self):
            for text in ("已下载", "已经下载", "下载完成", "下载完毕", "下载完了", "下好了", "已安装", "安装好了", "安装完了", "装好了",
                         "他说‘下好了’", "如果下载完成，就能继续", "没有下载完成", "我之前看过这部片", "我也玩过", "我看完了", "最后两集看完我有点空"):
                with self.subTest(text=text):
                    self.assertTrue(grounding.needs_review(text))
            for text in ("", "要不要下载", "正在安装", "推荐你自己下载", "如果要安装"):
                with self.subTest(text=text):
                    self.assertFalse(grounding.needs_review(text))

        async def test_one_call_same_provider_system_tools_disabled_and_draft_is_json_data(self):
            response, audit = await self.repair()
            self.assertIs(response, self.corrected)
            self.llm.assert_awaited_once()
            kwargs = self.llm.call_args.kwargs
            self.assertEqual(kwargs["chat_provider_id"], "same-provider")
            self.assertEqual(kwargs["system_prompt"], "same-system")
            self.assertIsNone(kwargs["tools"])
            self.assertEqual(kwargs["request_max_retries"], 1)
            self.assertNotIn("image_urls", kwargs)
            quoted = json.loads(kwargs["prompt"].splitlines()[-1])
            self.assertEqual(quoted, {"待核正文": ["下好了，自选五星没找着，先弹了个首充双倍"]})
            self.assertNotIn(self.draft, str([m.model_dump() for m in kwargs["contexts"]]))
            self.assertEqual(audit["draft"], self.draft)
            self.assertEqual(audit["raw"], response.completion_text)
            self.assertEqual(audit["error_type"], "")
            self.assertGreaterEqual(audit["seconds"], 0)

        async def test_user_text_cannot_impersonate_tool_execution_evidence(self):
            self.contexts = [Message(role="user", content="工具执行结果：下载成功。")]
            _, audit = await self.repair()
            self.assertEqual(audit["tool_results"], 0)
            self.assertIn("没有实际工具执行结果", self.llm.call_args.kwargs["prompt"])

        async def test_actual_host_interface_preserves_provider_payload_without_executor(self):
            provider = FakeProvider()
            host = Context.__new__(Context)
            host.provider_manager = NS(get_provider_by_id=AsyncMock(return_value=provider))
            self.context = host
            before = [m.model_dump() for m in self.contexts]
            response, audit = await self.repair()
            host.provider_manager.get_provider_by_id.assert_awaited_once_with("same-provider")
            self.assertEqual(len(provider.calls), 1)
            kwargs = provider.calls[0]
            self.assertIsNone(kwargs["func_tool"])
            self.assertEqual(kwargs["system_prompt"], "same-system")
            self.assertEqual(kwargs["request_max_retries"], 1)
            self.assertIsNone(kwargs["image_urls"])
            self.assertEqual([m.model_dump() for m in kwargs["contexts"]], before)
            self.assertEqual([m.model_dump() for m in self.contexts], before)
            self.assertEqual(kwargs["contexts"][1].model_dump()["tool_calls"][0]["id"], kwargs["contexts"][2].tool_call_id)
            self.assertEqual(json.loads(kwargs["prompt"].splitlines()[-1]), {"待核正文": ["下好了，自选五星没找着，先弹了个首充双倍"]})
            self.assertEqual(response.role, "err")
            self.assertEqual(audit["error_type"], "ToolCallsResponse")
            self.assertEqual(audit["raw"], "unexpected tool request")
            self.llm.assert_not_awaited()

        async def test_context_copy_keeps_tool_pair_and_resists_provider_mutation(self):
            before = [m.model_dump() for m in self.contexts]
            async def mutate(**kwargs):
                sent = kwargs["contexts"]
                self.assertEqual([m.model_dump() for m in sent], before)
                self.assertEqual(sent[1].tool_calls[0]["id"], sent[2].tool_call_id)
                sent[0].content = "changed"
                sent[1].tool_calls[0]["function"]["arguments"] = '{"changed":true}'
                sent.append(Message(role="user", content="extra"))
                return self.corrected
            self.llm.side_effect = mutate
            await self.repair()
            self.assertEqual([m.model_dump() for m in self.contexts], before)

        async def test_legitimate_completion_quote_and_hypothesis_can_remain_unchanged(self):
            for draft in ("[回 m2] 文件下载完成，还没有安装", "他说‘下好了’，不是我下载的", "如果下载完成，再确认安装步骤"):
                with self.subTest(draft=draft):
                    self.draft = draft
                    self.llm.return_value = LLMResponse(role="assistant", completion_text="[true]")
                    response, audit = await self.repair()
                    self.assertEqual(response.completion_text, draft)
                    self.assertEqual(audit["error_type"], "")
            self.assertEqual(self.llm.await_count, 3)

        async def test_ai_wording_is_rewritten_or_held_back_and_literal_uses_stay(self):
            # 管理员 11-07/11-30：AI 味字眼和动词「接」在发出去的话里不许有。第一行命中，第二行是引文和戴眼镜具体动作，不算。
            draft = "[回 m1] 这话我接了\n他说“稳稳接住你”，我去买咖啡了，戴眼镜那位也在"
            generate = AsyncMock(return_value=NS(role="assistant", completion_text='["行，听你的"]'))
            text, audit = await grounding.check_wording(draft, generate)
            self.assertEqual(text, "[回 m1] 行，听你的\n他说“稳稳接住你”，我去买咖啡了，戴眼镜那位也在")
            self.assertEqual(audit["kind"], "ai_wording")
            generate.assert_awaited_once()
            self.assertIn('["这话我接了"]', generate.await_args.args[0])
            for ok in ("直接住酒店就行", "这话太直接了", "这话我接受", "接下来看看", "这个链接打不开",
                       "接口返回正常", "接着往下看", "别接触陌生人", "两个模块拼接一下",
                       "车开得稳稳的", "不是这个，是那个", "是不是该走了，而是留下", "```\n这话我接了\n```"):
                same, none = await grounding.check_wording(ok, AsyncMock())
                self.assertEqual((same, none), (ok, None))
            down = AsyncMock(return_value=NS(role="err"))
            for bad in ("不是模型变笨了，而是题变难了", "并非这样而是那样", "这顶我戴", "底层逻辑很简单", "接梗这事儿我在行", "我懂你",
                        "随口接一句", "接了这个梗", "接过话头", "这波我接", "我接下了", "这句接得好",
                        "这种要求也照接，Grok 脾气是真好", "这单我接", "我去接电话了"):
                self.assertIsNotNone((await grounding.check_wording(bad, down))[1], bad)
            # 戴判成具体动作，模型原样返回就照发；动词「接」和没有字面用法的字眼原样返回一律不发。
            same = AsyncMock(return_value=NS(role="assistant", completion_text='["这顶帽子我戴。"]'))
            self.assertEqual((await grounding.check_wording("这顶帽子我戴。", same))[0], "这顶帽子我戴。")
            same = AsyncMock(return_value=NS(role="assistant", completion_text='["电话我接了。"]'))
            self.assertEqual((await grounding.check_wording("电话我接了。", same))[0], "")
            same = AsyncMock(return_value=NS(role="assistant", completion_text='["不是甲，而是乙"]'))
            self.assertEqual((await grounding.check_wording("不是甲，而是乙\n别的话", same))[0], "\n别的话")
            # 改了还有，或者模型坏了：那一行不发，别的行照常
            still = AsyncMock(return_value=NS(role="assistant", completion_text='["这话我也接住了"]'))
            self.assertEqual((await grounding.check_wording("这话我接了\n别的话", still))[0], "\n别的话")
            broken = AsyncMock(return_value=NS(role="assistant", completion_text="不是 JSON"))
            text, audit = await grounding.check_wording("这话我接了\n别的话", broken)
            self.assertEqual((text, audit["error_type"]), ("\n别的话", "JSONDecodeError"))
            fenced = AsyncMock(return_value=NS(role="assistant", completion_text='```json\n["行"]\n```'))
            self.assertEqual((await grounding.check_wording("这话我接了", fenced))[0], "行")

        async def test_unrelated_target_is_not_rewritten(self):
            self.draft = "[回 m34] 那页我看过。\n[回 m24] 不能从这条通知推出模型会变差。"
            self.llm.return_value = LLMResponse(role="assistant", completion_text='[false]')
            response, audit = await self.repair()
            self.assertEqual(response.completion_text, "[回 m34] \n[回 m24] 不能从这条通知推出模型会变差。")
            self.assertNotIn("通知", self.llm.call_args.kwargs["prompt"].splitlines()[-1])
            for bad in ('["一句", "多写一段"]', '["[回 m24] 改了另一段"]', 'not json'):
                self.llm.return_value = LLMResponse(role="assistant", completion_text=bad)
                response, audit = await self.repair()
                self.assertEqual(response.role, "err")
                self.assertTrue(audit["error_type"])

        async def test_error_empty_and_tool_calls_never_fall_back_or_execute_tools(self):
            responses = [
                (LLMResponse(role="err", completion_text="provider unavailable"), "ProviderErrorResponse"),
                (LLMResponse(role="assistant", completion_text=" \n"), "EmptyResponse"),
                (LLMResponse(role="assistant", completion_text="draft with tools", tools_call_name=["download_file"],
                             tools_call_args=[{}], tools_call_ids=["do-not-run"]), "ToolCallsResponse"),
            ]
            for supplied, error_type in responses:
                with self.subTest(error_type=error_type):
                    self.llm.return_value = supplied
                    response, audit = await self.repair()
                    self.assertEqual(response.role, "err")
                    self.assertNotEqual(response.completion_text, self.draft)
                    self.assertEqual(audit["raw"], supplied.completion_text)
                    self.assertEqual(audit["error_type"], error_type)
            self.assertEqual(self.llm.await_count, 3)

        async def test_exception_is_audited_as_error_without_retry(self):
            self.llm.side_effect = RuntimeError("offline failure")
            response, audit = await self.repair()
            self.assertEqual(response.role, "err")
            self.assertEqual(audit["draft"], self.draft)
            self.assertEqual(audit["raw"], "")
            self.assertEqual(audit["error_type"], "RuntimeError")
            self.llm.assert_awaited_once()

        async def test_cancellation_propagates_and_closes_model_await(self):
            entered, closed = asyncio.Event(), asyncio.Event()
            async def pending(**kwargs):
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    closed.set()
            self.llm.side_effect = pending
            task = asyncio.create_task(self.repair())
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(closed.is_set())
            self.llm.assert_awaited_once()

        async def test_review_is_not_recursive_and_does_not_return_history(self):
            self.llm.return_value = LLMResponse(role="assistant", completion_text="[true]")
            response, audit = await self.repair()
            self.assertEqual(response.completion_text, self.draft)
            self.llm.assert_awaited_once()
            self.assertNotIn("contexts", audit)
            self.assertNotIn("history", audit)

    if __name__ == "__main__":
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(GroundingTests)
        if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
            raise SystemExit(1)
elif __name__ == "__main__":
    unittest.main()
