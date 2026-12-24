"""记忆的写和用（管理员 10-26 定）：
- 每个聊天攒够约 40 条新消息、或安静 30 分钟（至少 5 条）后，便宜模型把这段记录整理成 person / event 笔记。
- 某人新增的 person 笔记够多了就重写一条 profile（长期印象），旧的作废。
- 每轮只检索当前新发言相关、且来自当前聊天的笔记；另有 ling_recall 工具。
- 不记：真人照片，任何人的真名、住址、电话、工作单位、学校。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime

import numpy as np

from .. import runtime, session
from ..prompt import reviewed_context
from ..transcript import turn_sources
from ..mode import paused_shadow_chats
from .store import RECALLABLE, MemoryStore, Note

BATCH = 40
QUIET = 30 * 60
MIN_BATCH = 5
PROFILE_AFTER = 8          # 上次重写印象后又攒了这么多条 person 才重写

EXTRACT_PROMPT = """下面是一段 QQ 聊天记录。你在帮“翎”（记录里的“翎（你）”）整理值得长期记住的事。
只记两类：
- person：关于某个群友的、以后聊天用得上的事（喜好、在玩什么、发生在他身上的事、和翎的相处）。subject 填输入中的 user_id。
- event：群里发生的、以后可能被提起的事（一起聊过的话题结论、群里的梗由来、约定）。
旧 MaiBot、旧翎的现实人设、行为和过渡期运行安排不写成记忆。当前翎的新事实按聊天原文记录。
不记：闲聊寒暄、一次性的玩笑、翎自己说过的话、任何人的真名、住址、电话、工作单位、学校、真人照片的内容。
每条只记一个事实，必须附 evidence 数组，引用输入中真实 msg_id 和不超过160字的原文 quote。
time 是消息记录时间，不等于事件发生时间。保留原句的动作、人数、日期、否定范围和计划状态。“打算”不能整理成已经发生。
person 的 subject 必须是所有引文的实际发言人，不能把他说的第三方、引用或媒体内容记到他身上。
这里只保留来源证据，不代表核实过内容真伪。没有值得记的就输出 []。
text 里不用分号。只输出 JSON 数组，例如：[{"kind":"person","subject":"100000004","text":"Alice 在玩赛博朋克","evidence":[{"msg_id":"123","quote":"我在玩赛博朋克"}]}]

聊天记录：
"""

PROFILE_PROMPT = """把下面关于群友“{name}”的零散记录，整理成翎对他的长期印象：有发言依据的喜好、近况和本人明确提出的交流偏好，
不超过 120 字，不写真名、住址、电话、单位、学校，不确定的别写成肯定的。不用分号。只输出印象正文。
输入带有笔记编号和来源标记。记录当事人的信息和原意，不替翎拟回话示例。旧笔记未核对原句，不要在汇总时变成已核实事实。来源可核对也不代表内容为真。

{notes}"""


class Memory:
    def __init__(self, store: MemoryStore):
        self.store = store

    # ---------- 模型 ----------

    async def embed(self, texts: list[str]) -> np.ndarray:
        provider = runtime.context.get_provider_by_id(runtime.cfg["memory"]["embedding_provider_id"])
        return np.array(await provider.get_embeddings(texts), dtype=np.float32)

    async def ask(self, prompt: str, chat: str) -> str:
        session.current.set(session.session_id(chat))
        provider = runtime.cfg["memory"]["provider_id"] or runtime.context.get_using_provider().meta().id
        resp = await runtime.context.llm_generate(chat_provider_id=provider, prompt=prompt)
        if resp.role == "err":
            raise RuntimeError(resp.completion_text)
        return resp.completion_text

    # ---------- 每轮带上 ----------

    @staticmethod
    def ready() -> bool:
        """未配向量模型时只做本地全文检索，不启动整理。"""
        return bool(runtime.cfg["memory"]["embedding_provider_id"])

    async def recall(self, chat: str) -> str:
        texts = [self.spoken(m) for m in runtime.transcript.recent(chat)
                 if m.msg_id in runtime.request_messages.get()]
        query = " ".join(t for t in texts if self.informative(t))[-300:]
        notes = await self.lookup(query, chat) if query else []
        return ("当前聊天可能相关的记忆（来源可核对，内容未核实。不替代本轮发言）：\n" +
                self.format(notes[:5])) if notes else ""

    @staticmethod
    def spoken(m) -> str:
        if m.is_self or m.shadow:
            return ""
        if getattr(m, "spoken_text", None) is not None:
            return m.spoken_text.strip()
        # 旧记录无独立正文，媒体、引用和转发不能安全归到发言人。
        if m.images or m.reply_to or m.quote_text or m.forward_text or re.search(r"\[|【|^\s*>", m.text):
            return ""
        return m.text.strip()

    @staticmethod
    def informative(text: str) -> bool:
        words = re.sub(r"[^\w\u4e00-\u9fff]", "", text)
        return (len(words) >= 4 and not re.match(r"^(?:不是|不对|说错|打错|更正|纠正|是这|是那)", words)
                and not re.fullmatch(r"(?:哈|呵|嗯|哦|啊|好|笑死|确实|是的|对的|错了)+", words))

    @staticmethod
    def format(notes: list[Note]) -> str:
        lines = []
        for n in notes:
            source = "; ".join(f"#{e['msg_id']} 作者{e['user_id']} "
                               f"{datetime.fromtimestamp(e['time']):%Y-%m-%d %H:%M}「{e['quote']}」" for e in n.evidence)
            content = reviewed_context("note", n.chat, n.id, n.text) or n.text
            lines.append(f"- 笔记#{n.id} 记于{datetime.fromtimestamp(n.time):%Y-%m-%d} {content[:240]} "
                         f"[来源{str(len(n.evidence)) + '条' if n.evidence else ''}：{source or (('汇总未逐句核对。' if n.source == 'profile' else '旧笔记未核对原句。') + n.source[:120])}]")
        return "\n".join(lines)

    async def lookup(self, query: str, chat: str) -> list[Note]:
        vec = None
        if self.ready():
            try:
                vec = (await asyncio.wait_for(self.embed([query]), timeout=5))[0]
            except (TimeoutError, ConnectionError):
                pass                       # 明确退回当前聊天的全文检索。
        notes = self.store.search(vec, query, 8, chat=chat)
        visible = []
        for note in notes:
            ids = [e["msg_id"] for e in note.evidence]
            if not any(runtime.transcript.is_withdrawn(chat, mid) for mid in ids):
                visible.append(note)
                if guard := turn_sources.get():
                    guard.ids.update(ids)
        return visible

    # ---------- 整理 ----------

    async def tick(self) -> None:
        if not runtime.cfg["memory"].get("write_enabled", True) or not self.ready():
            return
        paused = paused_shadow_chats(runtime.cfg)
        await self._backfill(paused=paused)
        chats = [c for (c,) in runtime.transcript.db.execute("SELECT DISTINCT chat FROM msgs")]
        for chat in chats:
            if chat not in paused:
                await self._digest(chat)

    async def _backfill(self, batch: int = 32, *, paused=()) -> None:
        """迁移脚本写进来的笔记没有向量（脚本连不上宿主的模型），这里每分钟补一批。"""
        rows = self.store.db.execute(f"SELECT id, text FROM notes WHERE {RECALLABLE} AND emb IS NULL "
                                     "AND coalesce(chat,'') NOT IN (SELECT value FROM json_each(?)) LIMIT ?",
                                     (json.dumps(sorted(paused)), batch)).fetchall()
        if rows:
            self.store.set_vectors([r[0] for r in rows], await self.embed([r[1] for r in rows]))

    async def _digest(self, chat: str) -> None:
        done = float(self.store.mark(f"digest:{chat}") or 0)
        saved = self.store.mark(f"digest-cursor:{chat}")
        cursor = tuple(json.loads(saved)) if saved else (done, "\uffff")
        new = sorted((m for m in runtime.transcript.recent(chat) if (m.time, m.msg_id) > cursor and not m.shadow and not m.skip_memory),
                     key=lambda m: (m.time, m.msg_id))
        if not new:
            return
        others = [m for m in new if not m.is_self]
        quiet = new and time.time() - new[-1].time >= QUIET
        if len(others) < BATCH and not (quiet and len(others) >= MIN_BATCH) and not self.store.mark(f"digest-pending:{chat}"):
            return
        covered, sources, inputs, chars = [], {}, [], 0
        for m in new:
            text = self.spoken(m)
            item = {"msg_id": m.msg_id, "user_id": m.user_id, "name": m.name,
                    "time": datetime.fromtimestamp(m.time).astimezone().isoformat(), "text": text}
            size = len(json.dumps(item, ensure_ascii=False)) + 2
            if text and sources and (len(sources) >= BATCH or chars + size > 8000):
                break
            covered.append(m)
            if text:
                sources[m.msg_id], chars = m, chars + size
                inputs.append(item)
        pending = "1" if len(covered) < len(new) else ""
        new = covered
        if not inputs:
            self.store.mark(f"digest-cursor:{chat}", json.dumps([new[-1].time, new[-1].msg_id]))
            self.store.mark(f"digest:{chat}", str(new[-1].time))
            self.store.mark(f"digest-pending:{chat}", pending)
            return
        raw = await self.ask(EXTRACT_PROMPT + json.dumps(inputs, ensure_ascii=False), chat)
        rejected = f"digest-rejected:{chat}:{new[0].msg_id}:{new[-1].msg_id}"
        try:
            match = re.search(r"\[.*\]", raw, re.S)
            items = json.loads(match.group(0) if match else raw)
            if not isinstance(items, list):
                raise ValueError("不是数组")
        except ValueError:
            self.store.mark(rejected, json.dumps({"input": inputs, "output": raw}, ensure_ascii=False))
            return
        notes = [n for item in items if (n := self.validated(item, sources, chat))]
        if len(notes) != len(items):
            self.store.mark(rejected, json.dumps({"input": inputs, "output": raw}, ensure_ascii=False))
        if notes:
            for note, vec in zip(notes, await self.embed([n.text for n in notes])):
                if not any(runtime.transcript.is_withdrawn(chat, e["msg_id"]) for e in note.evidence):
                    self.store.add(note, vec)
        self.store.mark(f"digest-cursor:{chat}", json.dumps([new[-1].time, new[-1].msg_id]))
        self.store.mark(f"digest:{chat}", str(new[-1].time))
        self.store.mark(f"digest-pending:{chat}", pending)
        names = {m.user_id: m.name for m in new}
        for uid in {n.subject for n in notes if n.subject}:
            await self._maybe_profile(uid, names.get(uid, uid), chat)

    def validated(self, item, sources: dict, chat: str) -> Note | None:
        if not isinstance(item, dict) or item.get("kind") not in ("person", "event") or not isinstance(item.get("text"), str):
            return None
        subject = str(item.get("subject", "")) if item["kind"] == "person" else ""
        refs = item.get("evidence")
        if not item["text"].strip() or not isinstance(refs, list) or not refs or len(refs) > 4:
            return None
        evidence = []
        for ref in refs:
            if not isinstance(ref, dict):
                return None
            m = sources.get(str(ref.get("msg_id", "")))
            quote = ref.get("quote")
            if (not m or m.chat != chat or not isinstance(quote, str) or not 2 <= len(quote) <= 160
                    or quote not in self.spoken(m) or (subject and subject != m.user_id) or (item["kind"] == "person" and not subject)):
                return None
            evidence.append({"msg_id": m.msg_id, "user_id": m.user_id, "time": m.time, "quote": quote})
        return Note(item["kind"], subject, chat, item["text"].strip(), max(e["time"] for e in evidence),
                    "chat:" + ",".join(e["msg_id"] for e in evidence), evidence=evidence)

    async def _maybe_profile(self, uid: str, name: str, chat: str) -> None:
        key = f"profile:{chat}:{uid}"
        last = float(self.store.mark(key) or 0)
        if self.store.count(uid, "person", last, chat=chat) < PROFILE_AFTER:
            return
        old = self.store.about(uid, "profile", 1, chat=chat)
        notes = [n for n in old + self.store.about(uid, "person", 20, chat=chat)
                 if not any(runtime.transcript.is_withdrawn(chat, e["msg_id"]) for e in n.evidence)]
        text = (await self.ask(PROFILE_PROMPT.format(name=name, notes=self.format(notes)), chat)).strip()
        if not text:
            return
        vec = (await self.embed([text]))[0]
        fresh = self.store.add(Note("profile", uid, chat, text, time.time(), "profile"), vec)
        if old:
            self.store.retire([n.id for n in old if n.id != fresh])
        self.store.mark(key, str(time.time()))
