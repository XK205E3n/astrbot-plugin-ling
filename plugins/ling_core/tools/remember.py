"""群友当面让翎记图、忘图、列出记过的名字。"""
from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp
from astrbot.core.agent.tool import FunctionTool

from .. import platform, runtime
from ..memory.images import IMAGE_TAG, REAL_PERSON, ImageMemory, base_name, embed


@dataclass
class RememberTool(FunctionTool):
    name: str = "ling_remember_image"
    description: str = ("有人当面让你记图时用 remember，以后所有群都认得。让你忘掉用 forget，问记过哪些用 list。"
                        "只记角色、动物、物品、地点或梗图，真人照片不记。name 写对方给的名字。"
                        "request_msg_id 填这一轮提出请求的消息编号，msg_id 填图片所在的消息编号，可加 #2 指第二张。"
                        "记完或忘完自然回一句，别照抄工具返回的内容。")
    parameters: dict = field(default_factory=lambda: {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["remember", "forget", "list"]},
        "request_msg_id": {"type": "string", "description": "这一轮请求记图或忘图的真实消息编号"},
        "msg_id": {"type": "string", "pattern": r"^[^#]+(?:#[1-9]\d*)?$", "description": "remember 的图片消息编号，可加 #n，默认第一张"},
        "name": {"type": "string", "description": "remember / forget 的名字，末尾括号里的版本说明不区分"}
    }, "required": ["action"]})

    def start(self):
        self.store = ImageMemory(runtime.data_dir / "image_memory.sqlite3")

    def close(self):
        self.store.db.close()

    async def call(self, context, action, request_msg_id="", msg_id="", name=""):
        if action == "list":
            labels = self.store.labels()
            return "记得的图：" + "、".join(labels) if labels else "还没人让你记过图。"
        chat = runtime.chat_of(context)
        requester = runtime.transcript.find(chat, request_msg_id)
        if requester is None or requester.is_self or request_msg_id not in runtime.request_messages.get():
            return "只在有人当面让你记图或忘图时用，先找到这一轮的请求消息。"
        if platform.user_key(requester.user_id) in runtime.cfg["image_memory"]["blocked_users"]:
            return "这个人让你记图你不记，随口婉拒，别提名单或规则。"
        label = base_name(name)
        if not label:
            return "先问清楚这张图叫什么。"
        if action == "forget":
            async with self.store.lock:
                gone = self.store.forget(label)
            return f"已经忘掉「{label}」，自然回一句。" if gone else f"没记过叫「{label}」的图。"
        mid, _, number = msg_id.partition("#")
        index = int(number) - 1 if number else 0
        msg = runtime.transcript.find(chat, mid)
        if msg is None or not 0 <= index < len(msg.images):
            return "这条消息里没有那张图，让对方单独重发。"
        path = msg.images[index]
        if not path or path.startswith("http") or not Path(path).is_file():
            return "图片还没存好或文件找不到了，稍后再试或让对方重发。"
        descriptions = IMAGE_TAG.findall(msg.text)
        if index >= len(descriptions) or descriptions[index] == "[图片]":
            return "还没看清这张图，等描述出来再记。"
        if REAL_PERSON.search(descriptions[index]):
            return "这张看着是真人照片，跟对方说一声真人照片不记。"
        if not runtime.cfg["image_memory"]["provider_id"]:
            return "现在还记不了图，跟对方说稍后再试。"
        try:
            async with self.store.lock:
                hash = hashlib.sha256(Path(path).read_bytes()).hexdigest()
                row = self.store.db.execute("SELECT emb FROM refs WHERE hash=? AND emb IS NOT NULL", (hash,)).fetchone()
                self.store.add(path, label, "member", requester.user_id, None if row else await embed(path))
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            return "这次没记上，跟对方说稍后再试。"
        return f"记住了「{label}」，以后所有群都认得。自然回一句记住了。"
