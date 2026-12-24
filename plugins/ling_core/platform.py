"""QQ 官方机器人平台：ID 映射、入站消息解析、出站发送。

宿主的 qq_official 适配器只用来收消息（websocket）。发不走适配器：它的
send_by_session 会丢掉 Reply 组件，msg_id 只认「该会话最后一条」，被动
回复窗口也没法管，所以这里自带一个精简 HTTP 发送端。协议全部实测过，
见 docs/qq-official-migration/send-format-reference.md。

官方只给 openid，拿不到群号和 QQ 号。配置里的名单（黑名单、管理员）
仍按人看得懂的群号、QQ 号写，靠 official_map.json 换算；群号要人登记一次
（管理员在群里发 /绑定群 群号），身份 ID 由程序自己记。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import random
import re
import time
from pathlib import Path

import aiohttp

from .transcript import Msg

API = "https://api.sgroup.qq.com"
TOKEN_URL = "https://api.bot.qq.com/app/getAppAccessToken"
FACE_TAG = re.compile(r"<faceType=\d+[^>]*>")
FACE_EXT = re.compile(r'ext="([^"]*)"')
AT_MARKUP = re.compile(r'<@!?([0-9A-Fa-f]{20,40})>|<qqbot-at-user\s+id="([0-9A-Fa-f]{20,40})"\s*/>')
SUFFIX = re.compile(r"\.[a-z0-9]{1,10}")
PASSIVE_WINDOW = 300.0    # 群被动回复：收到消息 5 分钟内最多回 5 条，超了要靠群主开的「主动发言」
PASSIVE_MAX = 5
GROUP_INFO_TTL = 600.0

_groups: dict[str, str] = {}    # 群号 -> group_openid
_users: dict[str, str] = {}     # openid（群里、私聊各一串）-> QQ 号
_bot_accounts: list[str] = []   # 给旧数据对齐/迁移脚本用的自身旧 QQ 号
_map_file: Path | None = None
_group_info: dict[str, tuple[float, dict]] = {}   # group_openid -> (取到的时刻, 群资料)
_token, _token_expires = "", 0.0
_http: aiohttp.ClientSession | None = None
_last_incoming: dict[str, list] = {}   # group_openid -> [msg_id, 收到时刻, 已回条数]


def init(data_dir: Path) -> None:
    global _map_file
    _map_file = data_dir / "official_map.json"
    try:
        data = json.loads(_map_file.read_text("utf-8"))
    except (OSError, ValueError):
        data = {}
    _groups.clear()
    _users.clear()
    _bot_accounts.clear()
    _groups.update(data.get("groups", {}))
    _users.update(data.get("users", {}))
    _bot_accounts.extend(str(x) for x in data.get("bot_accounts", []))


def _save_map() -> None:
    payload: dict = {"groups": _groups, "users": _users}
    if _bot_accounts:
        payload["bot_accounts"] = _bot_accounts
    tmp = _map_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(_map_file)


# ---------- 映射 ----------

def platform_id(cfg: dict) -> str:
    return cfg.get("official", {}).get("platform_id", "qqbot")


def is_official(chat: str, cfg: dict) -> bool:
    return chat.startswith(platform_id(cfg) + ":")


def group_openid(number: str) -> str:
    return _groups.get(str(number), "")


def group_no(openid: str) -> str:
    return next((no for no, oid in _groups.items() if oid == openid), "")


def qq_of(openid: str) -> str:
    return _users.get(openid, "")


def openids_of(qq: str) -> list[str]:
    return [oid for oid, no in _users.items() if no == str(qq)]


def user_key(user_id: str) -> str:
    """按 QQ 号写的名单用这个对：登记过的身份换成 QQ 号，没登记的原样。"""
    return qq_of(user_id) or user_id


def group_key(chat: str) -> str:
    """聊天 ID -> 群号。官方群查映射表，其余（旧 NapCat 记录）直接取最后一段。"""
    openid = chat.rpartition(":")[2]
    return group_no(openid) or openid


def bind_group(number: str, openid: str) -> None:
    _groups[str(number)] = openid
    _save_map()


def bind_user(openid: str, qq: str) -> None:
    _users[openid] = str(qq)
    _save_map()


def is_owner(sender: str, cfg: dict) -> bool:
    """管理员判定：身份换成 QQ 号后对 owner_qq。NapCat 记录里本来就是 QQ 号。"""
    return bool(sender) and user_key(str(sender)) in {str(q) for q in cfg.get("owner_qq", [])}


def owner_ids(cfg: dict) -> list[str]:
    """管理员在官方侧的全部 openid（群里和私聊的都算），给系统提示用。"""
    return [oid for q in cfg.get("owner_qq", []) for oid in openids_of(q)]


# ---------- 入站：官方事件 -> Msg ----------

def _face_text(text: str) -> str:
    def decode(match: re.Match) -> str:
        ext = FACE_EXT.search(match.group(0))
        try:
            return "[表情:" + json.loads(base64.b64decode(ext.group(1)).decode("utf-8"))["text"] + "]"
        except Exception:
            return "[表情]"
    return FACE_TAG.sub(decode, text)


def _ext_value(data: dict, key: str) -> str:
    for item in (data.get("message_scene") or {}).get("ext") or []:
        if str(item).startswith(key + "="):
            return str(item)[len(key) + 1:]
    return ""


def _shown(user: dict) -> str:
    # 群消息里 username 是 QQ 昵称、member_nickname 是群名片（没设名片时等于昵称）。
    # 群友看到的是群名片，旧记录里也是，所以名片优先。
    return str(user.get("member_nickname") or user.get("username") or "")


def official_msg(event, cfg: dict) -> Msg:
    """官方群/C2C 消息 -> Msg。user_id 是 openid，name 是群名片，nick 是 QQ 昵称（两个都记），
    reply_to 存被引用消息的 REFIDX（不是消息 id），ref_idx 存本条自己的 REFIDX（出站引用回复要用）。"""
    data = getattr(event.message_obj.raw_message, "raw_data", None) or {}
    author = data.get("author") or {}
    openid = str(author.get("id") or event.get_sender_id() or "")
    mentions = {str(m.get("id")): m for m in data.get("mentions") or [] if isinstance(m, dict)}
    self_openid = next((mid for mid, m in mentions.items() if m.get("bot") or m.get("is_you")), "")
    content = str(data.get("content") or "")

    def at_name(match: re.Match) -> str:
        mid = match.group(1) or match.group(2) or ""
        if mid == self_openid:
            return "@翎"
        return "@" + (_shown(mentions.get(mid) or {}) or mid[:6])

    text = _face_text(AT_MARKUP.sub(at_name, content)).strip()
    others = [mid for mid in mentions if mid != self_openid]

    images, files, marks = [], [], []
    for a in data.get("attachments") or []:
        kind = str(a.get("content_type") or "")
        url = str(a.get("url") or "")
        if not url:
            continue
        if kind.startswith("image"):
            images.append(url)
            marks.append("[图片]")
        elif kind.startswith(("voice", "audio")):
            marks.append("[语音]")      # 转写仍走宿主的 Record 组件，take_over 里替换成文字
        elif kind.startswith("video"):
            marks.append("[视频]")
        else:
            files.append({"name": str(a.get("filename") or "文件"), "size": int(a.get("size") or 0), "id": url})
            marks.append("[文件]")
    spoken = text
    text = " ".join(x for x in (text, *marks) if x)
    # 手打的「@翎 xxx」不是 QQ 的 @，平台不给 mentions。NapCat 那边一直把它算作被点名（11-09 加的），
    # 否则叫不醒她、画图也不认；官方通道的解析漏了这一条（11-26 补）。
    at_self = bool(self_openid) or any(re.match(rf"@{re.escape(n)}(?:\s|$)", spoken) for n in cfg.get("names", []) if n)

    reply_to, quote_text = "", ""
    if data.get("message_type") == 103:
        element = next(iter(data.get("msg_elements") or []), None)
        if isinstance(element, dict):
            quote_text = _face_text(str(element.get("content") or "")).strip()
        reply_to = _ext_value(data, "ref_msg_idx")

    card = data.get("ark_data") if isinstance(data.get("ark_data"), dict) else {}
    fields = card.get("fields") or {}
    if data.get("message_type") == 3:
        title = f"[卡片：{fields.get('title') or '小程序'} 来自{fields.get('source') or '未知来源'}]" if fields else "[卡片消息]"
        text = (text + " " if text else "") + title

    group_openid = str(data.get("group_openid") or "")
    if group_openid:   # 记住最近一条来信，出站被动回复挂它的 msg_id
        _last_incoming[group_openid] = [str(data.get("id") or ""), time.time(), 0]
    return Msg(chat=event.unified_msg_origin, msg_id=str(data.get("id") or event.message_obj.message_id),
               time=time.time(), user_id=openid, name=_shown(author) or openid[:6], nick=str(author.get("username") or ""),
               text=text, at_self=at_self, reply_to=reply_to, images=images,
               quote_text=quote_text, quote_name="", spoken_text=spoken, mentions=others, files=files,
               card_ark=card, ref_idx=_ext_value(data, "msg_idx"))


# ---------- 官方接口 ----------

def _credentials(cfg: dict) -> tuple[str, str]:
    from . import runtime
    inst = runtime.context.get_platform_inst(platform_id(cfg))
    return str(getattr(inst, "appid", "") or ""), str(getattr(inst, "secret", "") or "")


async def _session() -> aiohttp.ClientSession:
    global _http
    if _http is None or _http.closed:
        _http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90))
    return _http


async def _get_token(cfg: dict) -> str:
    global _token, _token_expires
    if _token and time.time() < _token_expires:
        return _token
    appid, secret = _credentials(cfg)
    async with (await _session()).post(TOKEN_URL, json={"appId": appid, "clientSecret": secret}) as resp:
        body = await resp.json(content_type=None)
    if not isinstance(body, dict) or not body.get("access_token"):
        raise RuntimeError(f"官方 access token 获取失败: {body}")
    _token, _token_expires = body["access_token"], time.time() + float(body.get("expires_in", 7200)) * 0.8
    return _token


async def _request(cfg: dict, method: str, path: str, payload: dict | None = None) -> dict:
    token = await _get_token(cfg)
    async with (await _session()).request(method, f"{API}{path}", json=payload,
                                          headers={"Authorization": f"QQBot {token}"}) as resp:
        body = await resp.json(content_type=None)
    if resp.status != 200 or not isinstance(body, dict):
        raise RuntimeError(f"官方接口 HTTP {resp.status}: {body}")
    return body


async def group_info(cfg: dict, openid: str) -> dict:
    """群名和群主给机器人开的权限（能不能主动发言），缓存 10 分钟。查不到就当没开。"""
    hit = _group_info.get(openid)
    if hit and time.time() - hit[0] < GROUP_INFO_TTL:
        return hit[1]
    try:
        info = await _request(cfg, "GET", f"/v2/groups/{openid}/info")
        state = await _request(cfg, "GET", f"/v2/groups/{openid}/bot_state")
        data = {"name": str(info.get("group_name") or ""), "proactive": state.get("allow_proactive_msg") is True}
    except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError):
        data = {}
    _group_info[openid] = (time.time(), data)
    return data


async def group_name(cfg: dict, openid: str) -> str:
    return (await group_info(cfg, openid)).get("name", "")


async def cache_files(m: Msg, limit: int) -> None:
    """附件地址会过期：收到文件时立刻存到本地（进沙箱时直接读）。超过沙箱输入上限的不存。"""
    from . import runtime
    folder = runtime.data_dir / "files"
    for file in m.files:
        url = file["id"]
        suffix = SUFFIX.search(Path(file["name"]).suffix.lower())
        try:
            async with (await _session()).get(url) as resp:
                resp.raise_for_status()
                if resp.content_length and resp.content_length > limit:
                    continue
                data = bytearray()
                async for block in resp.content.iter_chunked(1 << 16):
                    data.extend(block)
                    if len(data) > limit:
                        raise ValueError("too large")
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            continue
        folder.mkdir(exist_ok=True)
        path = folder / (hashlib.sha256(data).hexdigest()[:24] + (suffix[0] if suffix else ""))
        path.write_bytes(data)
        file["id"] = str(path)


def _passive_msg_id(openid: str) -> str:
    slot = _last_incoming.get(openid)
    if not slot:
        return ""
    if time.time() - float(slot[1]) < PASSIVE_WINDOW and int(slot[2]) < PASSIVE_MAX:
        slot[2] = int(slot[2]) + 1
        return str(slot[0])
    return ""    # 窗口过了或用满 5 条，只能发主动消息


def _markdown(text: str) -> str:
    # markdown 消息里尖括号会被当成标签，换成全角；其余符号实测原样显示，不动。
    return text.replace("<", "＜").replace(">", "＞")


async def send(chat: str, components: list, cfg: dict, *, reply_ref: str = "") -> dict | None:
    """把宿主组件发到官方聊天，返回接口回执。群聊先挂被动回复（窗口内、未满 5 条），
    挂不上就发主动消息；群主没开主动发言时发不了，返回 None。
    引用回复靠 reply_ref（目标消息的 REFIDX）。一条消息带一个媒体，和官方限制一致。"""
    openid = chat.rsplit(":", 1)[1]
    is_group = chat.split(":", 2)[1] == "GroupMessage"
    ats = [c for c in components if type(c).__name__ == "At"]
    text = "".join(str(getattr(c, "text", "") or "") for c in components if type(c).__name__ == "Plain")
    head = "".join(f'<qqbot-at-user id="{getattr(c, "qq", "")}" />' for c in ats if str(getattr(c, "qq", "")) != "all")
    payload: dict = {"msg_seq": random.randint(1, 10000)}
    media = next((c for c in components if type(c).__name__ in ("Image", "Record", "Video", "File")), None)
    if media is not None:
        file_type = {"Image": 1, "Video": 2, "Record": 3, "File": 4}[type(media).__name__]
        source = str(getattr(media, "path", "") or getattr(media, "file", "") or getattr(media, "file_", "") or getattr(media, "url", "") or "")
        payload.update(msg_type=7, media={"file_info": await _upload(cfg, "group" if is_group else "user", openid, file_type, source,
                                                                      getattr(media, "name", "") or "")},
                       content=text.strip() or None)
    elif ats or "**" in text:
        # 普通文本 @ 不了人，@ 必须走 markdown；** 加粗也只在 markdown 渲染
        payload.update(msg_type=2, markdown={"content": head + _markdown(text)})
    else:
        payload.update(msg_type=0, content=head + text)
    if is_group:
        if msg_id := _passive_msg_id(openid):
            payload["msg_id"] = msg_id
        elif not (await group_info(cfg, openid)).get("proactive"):
            return None
    if reply_ref:
        payload["message_reference"] = {"message_id": reply_ref}
    return await _request(cfg, "POST", f"/v2/groups/{openid}/messages" if is_group else f"/v2/users/{openid}/messages", payload)


async def _upload(cfg: dict, scope: str, openid: str, file_type: int, source: str, name: str = "") -> str:
    payload: dict = {"file_type": file_type, "srv_send_msg": False}
    path = Path(source.removeprefix("file://"))
    if path.is_file():
        payload["file_data"] = base64.b64encode(path.read_bytes()).decode("ascii")
    else:
        payload["url"] = source
    if name:
        payload["file_name"] = name
    root = f"/v2/groups/{openid}" if scope == "group" else f"/v2/users/{openid}"
    body = await _request(cfg, "POST", f"{root}/files", payload)
    return str(body.get("file_info") or "")


async def close() -> None:
    if _http is not None and not _http.closed:
        await _http.close()
