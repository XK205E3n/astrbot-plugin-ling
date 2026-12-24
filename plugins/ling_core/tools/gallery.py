"""翎的相册：选图、媒体行和发送账本。"""
from __future__ import annotations

import functools
import hashlib
import json
import random
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import astrbot.api.message_components as Comp
from astrbot.core import logger
from astrbot.core.agent.tool import FunctionTool

from .. import platform, runtime

REGISTRY_PATH = Path(__file__).resolve().parents[1] / "assets/gallery.json"
TZ = timezone(timedelta(hours=8))
KINDS = {"any": ("selfie", "life", "pov"), "me": ("selfie", "life"),
         **{k: (k,) for k in ("selfie", "life", "pov", "reference")}}
REF_KINDS = ("identity", "hair", "wardrobe", "expression", "pose", "makeup", "accessories", "place")


@functools.cache
def read_gallery():
    """登记表随仓库部署，部署会重启插件，读一次就够。画图的参考表也用它。"""
    return json.loads(REGISTRY_PATH.read_text("utf-8"))["photos"]


def taken(photo, now):
    when = photo["when"]
    return (not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", when)
            or datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=TZ).timestamp() <= now)


def matching(photos, kind, scene, topic, requested, now):
    pool = [p for p in photos if p["kind"] in KINDS[kind] and taken(p, now)
            and p["reply" if requested else "proactive"] and (requested or p["kind"] != "reference")]
    relaxed = []
    for drop in ("", "topic", "scene"):
        if drop:
            relaxed.append(drop)
        found = [p for p in pool if (not scene or "scene" in relaxed or p["scene"] == scene)
                 and (not topic or "topic" in relaxed or topic in p["topics"] or topic == p["reference_kind"])]
        if found:
            return found, [r for r in relaxed if {"scene": scene, "topic": topic}[r]]
    return [], []


def quota_kind(photo):
    return "reference:" + photo["reference_kind"] if photo["kind"] == "reference" else photo["kind"]


def card(photo):
    return {k: photo[k] for k in ("id", "kind", "reference_kind", "scene", "topics", "content",
                                  "memory", "when", "where", "outfit")}


NEXT = {"selected": "图片还没发出。把每张的媒体行原样单独写出来，配一句自然的短话。这些是数字角色图和画作。memory、when、where 是素材设定，不是真实拍摄或亲历。",
        "ok": "这只是清单，还没发图。要发就用 photo_id 选图。",
        "already_handled": "这条要图消息已经选过照片，别再选，也别重复写媒体行。",
        "all_recently_sent": "这类照片最近都发过了。自然说没有新的，不重发、不编新照片。",
        "photo_rest": "这段时间已到发图限额，简短说明暂时不能继续发，不编别的理由、不承诺恢复时间。",
        "no_match": "没有这种照片，简短说没有或问要不要看别的，别用网图冒充。",
        "not_now": "这次不主动分享，继续正常聊天，不提这次尝试。",
        "unavailable": "这次不能发图，简短说明暂时不可用，不编现实中的原因。",
        "no_request": "先从聊天记录找到要图消息的编号，填 request_msg_id 再选。"}
PARAMETERS = {"type": "object", "properties": {
    "action": {"type": "string", "enum": ["send", "browse"]},
    "kind": {"type": "string", "enum": list(KINDS), "description": "any 随便，me 翎出镜，selfie 自拍风格角色图，life 生活场景角色图，pov 视角图，reference 设定参考图。都不是现实自拍或亲历凭证"},
    "scene": {"type": "string", "enum": ["", "work", "home", "livehouse", "outing"]},
    "topic": {"type": "string", "enum": ["", "food", "drink", "scenery", "design", "work", "gaming", "music", "street", "night", *REF_KINDS]},
    "photo_id": {"type": "string", "description": "browse 里某张照片的 id，可空"},
    "count": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
    "requested": {"type": "boolean", "default": True, "description": "对方要图为 true。主动分享为 false"},
    "request_msg_id": {"type": "string", "description": "要图消息的编号。主动分享可空"}
}, "required": ["action"]}


@dataclass
class GalleryTool(FunctionTool):
    name: str = "ling_gallery"
    description: str = ("这是翎的数字角色图库，里面存的是角色形象、场景画作和设定参考，都不算现实照片或亲身经历。对方要看图时直接用 send 就好，不用先 browse，私聊里没指明是谁就默认选翎的图。"
                        "想挑特定某一张时先 browse 再填 photo_id。场景或主题一时没找到匹配的图，就先放宽主题、再放宽场景，类型保持不变。"
                        "主动分享时设 requested=false。每次收到新请求都重新查一次，别拿以前的记忆直接婉拒。"
                        "send 只是帮你把图挑出来，最后回复里记得把返回的那行媒体标记原样写上，图才会真发出去。查到什么状态就温和如实地告诉对方，需要时也可以顺口解释一下图库情况或张数限制。")
    parameters: dict = field(default_factory=lambda: PARAMETERS)

    def start(self):
        self.db = sqlite3.connect(runtime.data_dir / "gallery.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS sends (chat TEXT, at REAL, hash TEXT, kind TEXT, proactive INTEGER, card TEXT);
            CREATE INDEX IF NOT EXISTS sends_chat_time ON sends(chat, at);
            CREATE TABLE IF NOT EXISTS requests (chat TEXT, request TEXT, PRIMARY KEY(chat, request));
            CREATE TABLE IF NOT EXISTS picks (chat TEXT, photo TEXT, user TEXT, proactive INTEGER,
                PRIMARY KEY(chat, photo));
        ''')

    def close(self):
        self.db.close()

    def history(self, chat):
        return self.db.execute("SELECT * FROM sends WHERE chat=? ORDER BY at", (chat,)).fetchall()

    def quota(self, rows, now):
        start, group = None, []
        window = runtime.cfg["gallery"]["window_hours"] * 3600
        for row in rows:
            if start is None or row["at"] >= start + window:
                start, group = row["at"], []
            group.append(row)
        return group if start is not None and now < start + window else []

    def allows(self, rows, photo):
        cfg = runtime.cfg["gallery"]
        return len(rows) < cfg["per_window"] and sum(r["kind"] == quota_kind(photo) for r in rows) < cfg["per_kind"]

    def blocked(self, chat, user):
        cfg = runtime.cfg["gallery"]
        _, kind, _ = chat.split(":", 2)
        if kind == "GroupMessage" and platform.group_key(chat) in cfg["blocked_groups"]:
            return "group_blocked"
        return "user_blocked" if platform.user_key(user) in cfg["blocked_users"] else ""

    def proactive_block(self, rows, now):
        cfg = runtime.cfg["gallery"]
        if not cfg["proactive_enabled"]:
            return "proactive_disabled"
        rows = [r for r in rows if r["proactive"]]
        midnight = datetime.fromtimestamp(now, ZoneInfo(cfg.get("timezone", "Asia/Shanghai"))).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        if sum(r["at"] >= midnight for r in rows) >= cfg["proactive_per_day"]:
            return "daily_limit"
        if rows and now - rows[-1]["at"] < cfg["proactive_min_gap_hours"] * 3600:
            return "min_gap"
        return ""

    async def call(self, context, action="send", kind="any", scene="", topic="", photo_id="",
                   count=1, requested=True, request_msg_id=""):
        chat, now = runtime.chat_of(context), time.time()
        msg = runtime.transcript.find(chat, request_msg_id) if request_msg_id else None
        user = msg.user_id if msg else (chat.split(":", 2)[2] if ":FriendMessage:" in chat else "")
        if reason := self.blocked(chat, user):
            return self.result("unavailable", detail=reason)
        if requested and (not msg or msg.is_self):
            return self.result("no_request")
        if action == "send" and request_msg_id and self.db.execute(
                "SELECT 1 FROM requests WHERE chat=? AND request=?", (chat, request_msg_id)).fetchone():
            return self.result("already_handled")
        if action == "browse":
            requested = True
        if not requested:
            count = 1
        rows = self.history(chat)
        if not requested and (reason := self.proactive_block(rows, now)):
            return self.result("not_now", detail=reason)
        photos = read_gallery()
        if topic in REF_KINDS:
            kind = "reference"
        found, relaxed = matching(photos, kind, scene, topic, requested, now)
        if photo_id:
            found = [p for p in photos if p["id"] == photo_id and p["kind"] != "sticker" and taken(p, now)
                     and p["reply" if requested else "proactive"] and (requested or p["kind"] != "reference")]
            relaxed = []
        if not found:
            return self.result("no_match")
        recent = {r["hash"] for r in rows if r["at"] >= now - runtime.cfg["gallery"].get("repeat_window_hours", 24) * 3600}
        quota = self.quota(rows, now)
        if action == "browse":
            cards = [{**card(p), "recently_sent": p["sha256"] in recent,
                      "can_send_now": p["sha256"] not in recent and self.allows(quota, p)} for p in found]
            cards.sort(key=lambda c: (not c["can_send_now"], c["recently_sent"]))
            return self.result("ok", photos=cards[:10], total=len(cards), relaxed=relaxed)
        fresh = [p for p in found if p["sha256"] not in recent]
        if not fresh:
            return self.result("all_recently_sent")
        random.shuffle(fresh)
        picked = []
        for p in fresh:
            if len(picked) >= count:
                break
            if self.allows(quota, p):
                picked.append({**card(p), "media": f"[图 gallery:{p['id']}]"})
                quota.append({"kind": quota_kind(p)})
        if not picked:
            return self.result("photo_rest")
        with self.db:
            for p in picked:
                self.db.execute("INSERT OR REPLACE INTO picks VALUES (?,?,?,?)", (chat, p["id"], user, not requested))
            if request_msg_id:
                self.db.execute("INSERT INTO requests VALUES (?,?)", (chat, request_msg_id))
        return self.result("selected", photos=picked, relaxed=relaxed, fewer_than_asked=len(picked) < count)

    def result(self, status, **values):
        return json.dumps({"status": status, **values, "next_action": NEXT[status]}, ensure_ascii=False)

    async def resolve(self, chat, photo_id):
        if not self.active:
            return None
        # 选图时（call）已经查过黑名单、时间、额度和重复锁；这里只认本聊天选过的图。
        pick = self.db.execute("SELECT * FROM picks WHERE chat=? AND photo=?", (chat, photo_id)).fetchone()
        if not pick:
            return None
        photo = next(p for p in read_gallery() if p["id"] == photo_id)
        path = runtime.data_dir / "gallery" / photo["file"]
        try:
            data = path.read_bytes()
        except OSError:
            logger.warning(f"[ling_core] 相册图片读取失败：{photo_id}")
            return None
        if hashlib.sha256(data).hexdigest() != photo["sha256"]:
            logger.warning(f"[ling_core] 相册图片校验失败：{photo_id}")
            return None
        part = Comp.Image.fromFileSystem(str(path))
        # 媒体行后面才真正发送，先记账：发送失败或结果未知都不自动重试。
        with self.db:
            self.db.execute("INSERT INTO sends VALUES (?,?,?,?,?,?)",
                            (chat, time.time(), photo["sha256"], quota_kind(photo), pick["proactive"], json.dumps(card(photo), ensure_ascii=False)))
            self.db.execute("DELETE FROM picks WHERE chat=? AND photo=?", (chat, photo_id))
        return part, f"[图片：翎的图库画作 {photo['content'][:20]}]"

    def recent_context(self, chat):
        if not self.active or not runtime.cfg["gallery"].get("context_enabled", True):
            return ""
        cards = [json.loads(r["card"]) for r in self.history(chat) if r["at"] >= time.time() - runtime.cfg["gallery"].get("recent_context_hours", 3) * 3600]
        if not cards:
            return ""
        return "你刚发过的图库图片（以下是画面与素材设定。memory、when、where 不是现实经历或拍摄记录，追问时分清）\n" + "\n".join(
            json.dumps({k: p[k] for k in ("content", "memory", "when", "where")}, ensure_ascii=False) for p in cards)
