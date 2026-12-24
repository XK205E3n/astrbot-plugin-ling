"""回忆：翎想具体回想某件事时自己查记忆。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from astrbot.core import logger
from astrbot.core.agent.tool import FunctionTool

from .. import runtime
from ..memory.service import Memory
from ..memory.store import MemoryStore


@dataclass
class RecallTool(FunctionTool):
    name: str = "ling_recall"
    description: str = ("回想你记得的事：有人问“你还记得……吗”、提到以前聊过的人和事、或者你想确认某人的情况时用。"
                        "query 写要回想的人或事。查不到就照实说不记得，不要编。")
    parameters: dict = field(default_factory=lambda: {"type": "object", "properties": {
        "query": {"type": "string", "description": "要回想的人或事，比如“Alice 最近在玩什么”"}}, "required": ["query"]})

    def start(self):
        self.memory = Memory(MemoryStore(runtime.data_dir / "memory.sqlite3"))
        self.worker = asyncio.create_task(self._run())

    async def close(self):
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)

    async def _run(self):
        while True:
            await asyncio.sleep(60)                # 先等：插件初始化时宿主还没加载完提供商（10-27 启动即报找不到嵌入模型）
            try:                                   # 后台整理出错不能停，下一分钟接着来
                await self.memory.tick()
            except Exception:
                logger.exception("[ling_memory] 整理记忆出错")

    async def context(self, chat: str) -> str:
        if not self.active:
            return ""
        return await self.memory.recall(chat)

    async def call(self, context, query: str) -> str:
        notes = await self.memory.lookup(query, runtime.chat_of(context))
        if not notes:
            return "想不起来有这回事。照实说不记得，别编。"
        return self.memory.format(notes) + "\n仅当前聊天的记录。来源可核对不等于内容已核实，按需引用，别编。"
