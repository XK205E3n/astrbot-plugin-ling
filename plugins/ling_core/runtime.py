"""接管插件运行时：工具通过这里拿聊天记录、配置、数据目录，发图片等媒体。由 main.Main 启动时填好。"""
from __future__ import annotations

import json
import asyncio
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from astrbot.core.message.message_event_result import MessageChain

from .mode import is_shadow
from . import platform
from .transcript import Msg, Transcript, turn_sources

context: Any = None          # 宿主 star.Context
cfg: dict = {}               # 本插件配置（_conf_schema.json）
transcript: Transcript
data_dir: Path
request_messages: ContextVar[frozenset[str]] = ContextVar("ling_request_messages", default=frozenset())
current_system_prompt: ContextVar[str] = ContextVar("ling_current_system_prompt", default="")
_shadow_log = None
_send_lock = asyncio.Lock()
_last_send = None
# 输出里的 `[图 前缀:编号]` 由对应工具解析成要发的组件：前缀 -> async (chat, 编号) -> (组件, 记录里显示的文字) 或 None
media: dict[str, Callable[[str, str], Awaitable[tuple[Any, str] | None]]] = {}
# 让某个聊天马上开一轮（例如画好了图），reason 告诉翎为什么醒；由 main 填
wake: Callable[[str, str], None] = lambda chat, reason: None
# 每轮系统提示里附加的段落：聊天 -> 文字（空字符串就不加）。相册“刚发过的图”、说话习惯、记忆都从这里进
context_blocks: list[Callable[[str], str]] = []
group_names: dict[str, str] = {}   # 聊天 -> 群名；旧聊天重启后先留空，收到消息时更新


def init(ctx, config: dict, data: Path) -> None:
    global context, cfg, transcript, data_dir, _shadow_log, _send_lock, _last_send
    context, cfg, data_dir = ctx, config, data
    _send_lock, _last_send = asyncio.Lock(), None
    from .prompt import load_context_reviews
    load_context_reviews(data / "context_reviews.json")
    transcript = Transcript(data / "transcript.db")
    group_names.clear()
    group_names.update((chat, "") for (chat,) in transcript.db.execute("select distinct chat from msgs")
                       if chat.split(":", 2)[1] == "GroupMessage")
    _shadow_log = open(data / "shadow.jsonl", "a", encoding="utf-8")


def log_shadow(record: dict) -> None:
    _shadow_log.write(json.dumps({"time": time.time(), **record}, ensure_ascii=False) + "\n")
    _shadow_log.flush()


async def send(chat: str, components: list, text: str, reply_to: str = "", *, source_msg_id: str = "", metrics: list | None = None, still_needed: Callable[[], bool] | None = None,
               mention_id: str = "") -> bool:
    """发一条消息（文字、图片等组件）并记进聊天记录；影子模式只记日志。text 是这条在记录里显示的样子。
    mention_id：本段要 @ 的人（官方传 openid；At 组件的值已经按渠道放好时可不传）。"""
    if is_shadow(chat, cfg):
        log_shadow({"chat": chat, "send": text})
        return False
    global _last_send
    queued = time.monotonic()
    async with _send_lock:
        interval = max(0, float(cfg.get("send_interval_seconds", 0.5)))
        wait = 0 if _last_send is None else _last_send + interval - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        # A config reload may remove a chat from the live set while it waits.
        if is_shadow(chat, cfg):
            log_shadow({"chat": chat, "send": text})
            return False
        guard = turn_sources.get()
        if (guard and guard.withdrawn) or transcript.is_withdrawn(chat, source_msg_id or reply_to):
            return False
        if still_needed and not still_needed():
            return False
        began = time.monotonic()
        sample = {"queued_seconds": round(began - queued, 4), "started_at": time.time(),
                  "ok": False, "ack_at": None, "error_type": "",
                  "gap_after_previous_request_seconds": None if _last_send is None else round(began - _last_send, 4)}
        try:
            if platform.is_official(chat, cfg):
                if mention_id:     # 官方要 openid 才 @ 得动人
                    for i, c in enumerate(components):
                        if type(c).__name__ == "At":
                            components[i] = type(c)(qq=mention_id)
                            break
                # 只有带 Reply 组件的那条显示引用。同一轮后面的消息也带着 source_msg_id（只用来记「回应的是哪条」），
                # 11-26 曾把它一并当成要显示的引用，连发几条每条都引用同一句话，对方被连着提醒。
                quoting = reply_to and any(type(c).__name__ == "Reply" for c in components)
                reply_ref = next((m.ref_idx for m in reversed(transcript.recent(chat)) if reply_to in (m.msg_id, m.ref_idx)), "") if quoting else ""
                if not await platform.send(chat, components, cfg, reply_ref=reply_ref):
                    sample["error_type"] = "ProactiveBlocked"
                    # 群主没开主动发言、又没有可挂的来信：这句发不出去，不能记成她说过
                    return False
            elif not await context.send_message(chat, MessageChain(components)):
                raise RuntimeError("未找到当前聊天的发送平台")
            sample["ok"], sample["ack_at"] = True, time.time()
        except (Exception, asyncio.CancelledError) as error:
            sample["error_type"] = type(error).__name__
            raise
        finally:
            finished = time.monotonic()
            sample["api_seconds"] = round(finished - began, 4)
            _last_send = finished
            if metrics is not None:
                metrics.append(sample)
    # 记下发出去的图在本地的位置，之后有人让她把这张图转给别人时按原图重发（11-10）。按类名认，免得这里导入宿主组件。
    files = [c.path for c in components if type(c).__name__ == "Image" and getattr(c, "path", "")]
    transcript.add(Msg(chat=chat, msg_id=f"self-{time.time_ns()}", time=time.time(), user_id="self",
                       name="翎", text=text, is_self=True, reply_to=reply_to, source_msg_id=source_msg_id or reply_to, sent_files=files))
    return True


def chat_of(tool_context) -> str:
    """工具 call() 收到的 context → 当前聊天的 unified_msg_origin。"""
    return tool_context.context.event.unified_msg_origin

def tool_active(name: str) -> bool:
    tool = context.get_llm_tool_manager().get_func(name)
    return tool is not None and tool.active
