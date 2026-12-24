"""宿主工具循环：整批工具完成后，才允许接入群里的新消息。"""
import asyncio
from time import perf_counter
from contextlib import aclosing

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.message import Message
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.astr_agent_context import AgentContextWrapper, AstrAgentContext
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.exceptions import ProviderNotFoundError
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.provider import Provider
from astrbot.core.tools.computer_tools.util import (
    LOCAL_NETWORK_POLICY_NOTICE, get_local_permission_policy, is_local_runtime,
)
from astrbot.core.utils.astrbot_path import get_astrbot_system_tmp_path


class _LiveRunner(ToolLoopAgentRunner):
    def __init__(self, on_tool_round):
        super().__init__()
        self.on_tool_round = on_tool_round
        self.model_calls = []

    async def _iter_llm_responses(self, *, include_model=True):
        from .tools.progress import progress_turn
        task = progress_turn.get()
        began = perf_counter()
        if task:
            task.model_since = began
        recorded = False
        try:
            async with aclosing(super()._iter_llm_responses(include_model=include_model)) as responses:
                async for response in responses:
                    if not response.is_chunk:
                        record = {"seconds": round(perf_counter() - began, 4),
                                  "provider": self.provider.provider_config.get("id", ""),
                                  "kind": "tool_selection" if response.tools_call_name else "answer",
                                  "error_type": "ProviderErrorResponse" if response.role == "err" else ""}
                        if response.usage is not None:
                            record["input_tokens"] = response.usage.input
                            record["output_tokens"] = response.usage.output
                        self.model_calls.append(record)
                        recorded = True
                    yield response
        except (Exception, asyncio.CancelledError) as error:
            if not recorded:
                self.model_calls.append({"seconds": round(perf_counter() - began, 4),
                                         "provider": self.provider.provider_config.get("id", ""),
                                         "kind": "unknown", "error_type": type(error).__name__})
            raise
        finally:
            if task:
                task.model_since = None

    async def step(self):
        async with aclosing(super().step()) as step:
            async for response in step:
                yield response
        if not self.done() and not self._is_stop_requested():
            await self.on_tool_round(self.run_context)


async def run(context, event, provider_id, prompt, system_prompt, content_parts,
              tools, hooks, on_tool_round, contexts=None, max_steps=128, model_timings=None, max_retries=None):
    """返回宿主响应和可重想的上下文；未发送的最终草稿不进入上下文。"""
    provider = await context.provider_manager.get_provider_by_id(provider_id)
    if not provider or not isinstance(provider, Provider):
        raise ProviderNotFoundError(f"Provider {provider_id} not found")
    previous = [m.model_dump() if isinstance(m, Message) else m for m in contexts or []]
    request = ProviderRequest(
        prompt=prompt, system_prompt=system_prompt or "", func_tool=tools,
        contexts=[m for m in previous if m["role"] != "system"],
        extra_user_content_parts=content_parts or [],
    )
    run_context = AgentContextWrapper(context=AstrAgentContext(context=context, event=event))
    # 跟 Context.tool_loop_agent 保持一致，避免绕过宿主的本地运行权限提示。
    if tools and any((tool := tools.get_tool(name)) is not None and tool.active
                     for name in ("astrbot_execute_shell", "astrbot_shell_session", "astrbot_execute_python")):
        if is_local_runtime(run_context):
            policy = get_local_permission_policy(run_context)
            if policy.allow_execution and not policy.allow_network and LOCAL_NETWORK_POLICY_NOTICE not in request.system_prompt:
                request.system_prompt += f"\n{LOCAL_NETWORK_POLICY_NOTICE}\n"
    options = {}
    if tools and (read_tool := tools.get_tool("astrbot_file_read_tool")):
        options = {"tool_result_overflow_dir": get_astrbot_system_tmp_path(), "read_tool": read_tool}
    runner = _LiveRunner(on_tool_round)
    await runner.reset(provider=provider, request=request, run_context=run_context,
                       tool_executor=FunctionToolExecutor(), agent_hooks=hooks or BaseAgentRunHooks(),
                       streaming=False, request_max_retries=max_retries, **options)
    try:
        async with aclosing(runner.step_until_done(max_steps)) as steps:
            async for _ in steps:
                pass
    except asyncio.CancelledError:
        runner.request_stop()
        raise
    finally:
        if model_timings is not None:
            model_timings.extend(runner.model_calls)
    response = runner.get_final_llm_resp()
    if response is None:
        raise RuntimeError("Agent did not produce a final LLM response")
    retained = [m for m in run_context.messages if m.role != "system"]
    if retained and retained[-1].role == "assistant" and not retained[-1].tool_calls:
        retained.pop()
    return response, retained
