"""群聊记录：每个聊天一份，存 SQLite，重启后接着用（旧 MaiBot 重启会吞掉正在等的消息）。"""
from __future__ import annotations

import json
import sqlite3
import time
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path

KEEP_PER_CHAT = 300          # 每个聊天在库里留多少条
RENDER_LIMIT = 60            # 一轮最多给模型看多少条
RENDER_WINDOW = 3 * 3600     # 以及最多往回看多久


@dataclass
class Msg:
    chat: str                # unified_msg_origin
    msg_id: str
    time: float
    user_id: str
    name: str
    text: str                # 渲染好的正文（图片、表情、引用都已转成文字标记）
    is_self: bool = False
    at_self: bool = False
    reply_to: str = ""       # 引用的消息 id
    images: list[str] = field(default_factory=list)   # 本条图片：收到时是 url，存到本地后换成路径
    shadow: bool = False     # 影子模式下翎“想说”的话
    quote_text: str = ""
    quote_name: str = ""
    forward_text: str = ""   # 转发历史单独存放，不作为转发者本人的新发言整理记忆。
    forward_images: list[str] = field(default_factory=list)
    spoken_text: str | None = None  # 只有本人输入的文字；None 表示旧记录尚未分离媒体和引用。
    mentions: list[str] = field(default_factory=list)
    meme_image: bool = False  # 本条直接图片全部为反应梗图或QQ贴图。
    skip_memory: bool = False  # 暂停群的来信只保留原文，恢复后也不补做摘要。
    meme_interest: bool = False  # 梗本身与技术或具体知识相关。
    meme_offer: bool = False     # 已为这条消息留出一次主动参与的机会。
    own_forward_images: int | None = None
    withdrawn_at: float | None = None
    withdrawn: bool = False
    source_msg_id: str = ""       # 已发整段所针对的原消息；与本行是否显示 QQ 引用分开保存。
    to_ling: bool | None = None   # 跟她来回过的人没 @ 她又说话时，判断是不是还在跟她说；None＝没判断过。
    sent_files: list[str] = field(default_factory=list)   # 她自己发的图在本地的路径，转给别人时用；11-10 之前的记录没有。
    ref_idx: str = ""             # 官方平台：本条的 REFIDX，出站引用回复用（NapCat 无此字段）。
    nick: str = ""                # QQ 昵称。name 是群名片（群里看到的称呼）；两个都可能变，各记各的。NapCat 时代的旧记录没有。
    files: list[dict] = field(default_factory=list)   # 收到的文件 {name, size, id}；id 是 NapCat 文件编号，只在它内存里留一天。
    card_ark: dict = field(default_factory=dict)     # 官方渠道的卡片消息（小程序等）：title/source/preview。


class TurnSources:
    """同一轮读取过的消息，可在模型等待或发送排队期间被撤回。"""
    def __init__(self):
        self.ids = set()
        self.withdrawn = set()

    def watch(self, messages):
        for m in messages:
            if not m.withdrawn:
                self.ids.add(m.msg_id)
                if m.reply_to:
                    self.ids.add(m.reply_to)


turn_sources: ContextVar[TurnSources | None] = ContextVar("ling_turn_sources", default=None)
WITHDRAWN = "[消息已撤回]"


class Transcript:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.execute("create table if not exists msgs (chat text, msg_id text, time real, data text)")
        self.db.execute("create index if not exists msgs_chat_time on msgs (chat, time)")
        self.db.execute("create table if not exists meme_offers (chat text primary key, at real, msg_id text)")
        self.db.execute("create table if not exists withdrawals (chat text, msg_id text, primary key(chat,msg_id))")
        self.cache: dict[str, list[Msg]] = {}

    def recent(self, chat: str) -> list[Msg]:
        if chat not in self.cache:
            rows = self.db.execute("select data from msgs where chat=? and coalesce(json_extract(data,'$.shadow'),0)=0 "
                                   "order by time desc limit ?",
                                   (chat, KEEP_PER_CHAT)).fetchall()
            self.cache[chat] = [Msg(**json.loads(r[0])) for r in reversed(rows)]
        return self.cache[chat]

    def is_withdrawn(self, chat, mid):
        return bool(mid) and self.db.execute("select 1 from withdrawals where chat=? and msg_id=?", (chat, mid)).fetchone() is not None

    @staticmethod
    def _scrub_quote(m):
        m.quote_text = WITHDRAWN
        # 历史存储里的引用转发和本条转发可能共用一组图片，不能把引用的图当作当前附件。
        if "引用消息所含的" in m.forward_text:
            m.forward_text = m.forward_text.partition("引用消息所含的")[0]
            m.forward_images = m.forward_images[:m.own_forward_images] if m.own_forward_images is not None else []

    def withdraw(self, chat, mid, sender, when):
        with self.db:
            if not self.db.execute("insert or ignore into withdrawals values(?,?)",(chat, mid)).rowcount:
                return False
            row = self.db.execute("select data from msgs where chat=? and msg_id=? limit 1",(chat,mid)).fetchone()
            old = Msg(**json.loads(row[0])) if row else None
            marker = Msg(chat, mid, old.time if old else time.time(), sender, old.name if old else sender,
                         WITHDRAWN, is_self=bool(old and old.is_self), spoken_text="", skip_memory=True, withdrawn=True, withdrawn_at=when)
            if old:
                self.db.execute("update msgs set data=? where chat=? and msg_id=?", (self._dump(marker), chat, mid))
            else:
                self.db.execute("insert into msgs values(?,?,?,?)", (chat,mid,marker.time,self._dump(marker)))
            for rowid, raw in self.db.execute("select rowid,data from msgs where chat=? and json_extract(data,'$.reply_to')=?", (chat,mid)).fetchall():
                quote = Msg(**json.loads(raw))
                self._scrub_quote(quote)
                self.db.execute("update msgs set data=? where rowid=?", (self._dump(quote),rowid))
            self.db.execute("delete from meme_offers where chat=? and msg_id=?", (chat,mid))
        if chat in self.cache:
            for i, m in enumerate(self.cache[chat]):
                if m.msg_id == mid:
                    self.cache[chat][i] = marker
                elif m.reply_to == mid:
                    self._scrub_quote(m)
            if old is None:
                self.cache[chat].append(marker)
                del self.cache[chat][:-KEEP_PER_CHAT]
        return True

    def add(self, m: Msg) -> None:
        if m.shadow:             # 候选留在 turns/shadow 日志，不是群友听过的话。
            return
        if self.is_withdrawn(m.chat, m.msg_id):
            return
        if self.is_withdrawn(m.chat, m.reply_to):
            self._scrub_quote(m)
        msgs = self.recent(m.chat)
        msgs.append(m)
        del msgs[:-KEEP_PER_CHAT]
        self.db.execute("insert into msgs values (?, ?, ?, ?)", (m.chat, m.msg_id, m.time, self._dump(m)))
        self.db.commit()

    def save(self, m: Msg) -> None:
        """改过 m 的字段（图片存到本地、补上图片描述）后写回。"""
        if self.is_withdrawn(m.chat, m.msg_id):
            return
        if self.is_withdrawn(m.chat, m.reply_to):
            self._scrub_quote(m)
        self.db.execute("update msgs set data=? where chat=? and msg_id=?", (self._dump(m), m.chat, m.msg_id))
        self.db.commit()

    def find(self, chat: str, msg_id: str) -> Msg | None:
        return next((m for m in reversed(self.recent(chat)) if m.msg_id == msg_id), None)

    def offer_meme(self, m: Msg) -> bool:
        """每群十分钟至多考虑一张主动梗图；沉默也算用掉这次机会。"""
        with self.db:
            cursor = self.db.execute("insert into meme_offers values(?,?,?) on conflict(chat) do update "
                                     "set at=excluded.at,msg_id=excluded.msg_id where excluded.at>=meme_offers.at+600",
                                     (m.chat, m.time, m.msg_id))
        return cursor.rowcount == 1

    def prune(self) -> None:
        """每个聊天只留最近 KEEP_PER_CHAT 条。"""
        for (chat,) in self.db.execute("select distinct chat from msgs").fetchall():
            self.db.execute("delete from msgs where chat=? and time < (select min(time) from "
                            "(select time from msgs where chat=? order by time desc limit ?))", (chat, chat, KEEP_PER_CHAT))
        self.db.commit()

    def window(self, chat: str) -> list[Msg]:
        cutoff = time.time() - RENDER_WINDOW
        return [m for m in self.recent(chat) if m.time >= cutoff][-RENDER_LIMIT:]

    @staticmethod
    def _dump(m: Msg) -> str:
        return json.dumps(asdict(m), ensure_ascii=False)
