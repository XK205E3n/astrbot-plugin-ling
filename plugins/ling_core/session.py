"""OpenCode Go 要求每个请求带 `x-opencode-session`，一个对话一个稳定 ID（缺了返回 400 MissingSessionID）。
宿主只会发自己的 `x-astrbot-conversation-id`，所以在一轮开始时设好当前聊天，替换 OpenAI 兼容源构造请求头的函数。
User-Agent `Agent-Ling/1.0` 在宿主后台该提供商的自定义请求头里配（缺了会被 Cloudflare 1010 拦）。
"""
from __future__ import annotations

import re
from contextvars import ContextVar

from astrbot.core.provider import headers
from astrbot.core.provider.sources import openai_source

SESSION_HEADER = "x-opencode-session"
current: ContextVar[str] = ContextVar("ling_session", default="")


def session_id(chat: str) -> str:
    return "agent-ling-" + re.sub(r"[^A-Za-z0-9_.-]", "_", chat)[:96]


def _conversation_headers(conversation_id: str | None) -> dict[str, str]:
    out = headers.build_conversation_headers(conversation_id)
    if sid := current.get():
        out[SESSION_HEADER] = sid
    return out


openai_source.build_conversation_headers = _conversation_headers
