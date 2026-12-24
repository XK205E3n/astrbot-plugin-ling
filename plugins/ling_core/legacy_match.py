"""旧通道（NapCat）身份与私聊自动对齐：按唯一群名片/昵称在线接回旧记录和记忆，不再停服跑脚本。"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

from astrbot.core import logger

from . import platform, runtime
from .transcript import Msg

OLD_PREFIX = "napcat:FriendMessage:"
_pending_groups: dict[str, dict[str, str]] = {}     # 群 chat -> {旧 QQ 号: 最近群名片}
_pending_friends: dict[str, set[str]] = {}         # 私聊未迁旧 QQ 号 -> {已知名字}


def enabled() -> bool:
    return bool(runtime.cfg.get("official", {}).get("auto_match_legacy", True))


def _memory_db():
    from . import tools
    recall = getattr(tools, "recall", None)
    return recall.memory.store.db if recall and getattr(recall, "memory", None) else None


def _draw_db():
    from . import tools
    draw = getattr(tools, "draw", None)
    return draw._store.db if draw and getattr(draw, "_store", None) else None


def _names_of(m_or_d) -> set[str]:
    if isinstance(m_or_d, Msg):
        raw = {m_or_d.name, m_or_d.nick, *( [m_or_d.user_id[:6]] if False else [] )}
        if m_or_d.name == m_or_d.user_id[:6]:
            raw.discard(m_or_d.name)
    else:
        raw = {str(m_or_d.get("name") or ""), str(m_or_d.get("nick") or "")}
    return {n for n in raw if n and n != "翎"}


def _rewrite_group_user(chat: str, qq: str, openid: str) -> None:
    platform.bind_user(openid, qq)
    tr = runtime.transcript
    for rowid, raw in tr.db.execute(
        "SELECT rowid, data FROM msgs WHERE chat=? AND json_extract(data,'$.user_id')=?", (chat, qq)
    ).fetchall():
        data = json.loads(raw)
        data["user_id"] = openid
        tr.db.execute("UPDATE msgs SET data=? WHERE rowid=?", (json.dumps(data, ensure_ascii=False), rowid))
    tr.db.commit()
    for m in tr.cache.get(chat, ()):
        if m.user_id == qq:
            m.user_id = openid

    if mdb := _memory_db():
        mdb.execute("UPDATE notes SET subject=? WHERE chat=? AND kind IN ('person','profile') AND subject=?", (openid, chat, qq))
        for nid, raw in mdb.execute("SELECT id, evidence FROM notes WHERE chat=? AND evidence!='[]'", (chat,)).fetchall():
            ev = json.loads(raw)
            if any(e.get("user_id") == qq for e in ev):
                for e in ev:
                    if e.get("user_id") == qq:
                        e["user_id"] = openid
                mdb.execute("UPDATE notes SET evidence=? WHERE id=?", (json.dumps(ev, ensure_ascii=False), nid))
        old_key, new_key = f"profile:{chat}:{qq}", f"profile:{chat}:{openid}"
        if row := mdb.execute("SELECT value FROM marks WHERE key=?", (old_key,)).fetchone():
            if not mdb.execute("SELECT 1 FROM marks WHERE key=?", (new_key,)).fetchone():
                mdb.execute("UPDATE marks SET key=? WHERE key=?", (new_key, old_key))
            else:
                mdb.execute("DELETE FROM marks WHERE key=?", (old_key,))
        mdb.commit()

    if ddb := _draw_db():
        ddb.execute("UPDATE draws SET user=? WHERE session=? AND user=?", (openid, chat, qq))

    archive = runtime.data_dir / "archive.sqlite3"
    if archive.is_file():
        with sqlite3.connect(archive) as conn:
            conn.execute("UPDATE items SET requester=? WHERE chat=? AND requester=?", (openid, chat, qq))

    style_file = runtime.data_dir / "group_style.json"
    if style_file.is_file():
        style = json.loads(style_file.read_text("utf-8"))
        changed = False
        for rule in style.get("rules", {}).values():
            if rule.get("chat") == chat and rule.get("requester_id") == qq:
                rule["requester_id"] = openid
                changed = True
        if changed:
            tmp = style_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(style, ensure_ascii=False, indent=1), "utf-8")
            tmp.replace(style_file)

    if qq in _pending_groups.get(chat, {}):
        del _pending_groups[chat][qq]
    logger.info(f"[ling_core] 自动对齐群身份 {chat}：{qq} → {openid}")


def _match_group(chat: str) -> None:
    old_side = _pending_groups.get(chat)
    if not old_side:
        return
    tr = runtime.transcript
    by_name: dict[str, set[str]] = defaultdict(set)
    for (raw,) in tr.db.execute("SELECT data FROM msgs WHERE chat=? ORDER BY time", (chat,)):
        d = json.loads(raw)
        uid = str(d.get("user_id") or "")
        if uid and uid != "self" and not d.get("is_self") and not uid.isdigit():
            for nm in _names_of(d):
                by_name[nm].add(uid)
    old_counts: dict[str, int] = defaultdict(int)
    for nm in old_side.values():
        if nm and nm != "翎":
            old_counts[nm] += 1
    claimed = {oid for oid in platform._users if not oid.isdigit()}
    for qq, nm in list(old_side.items()):
        if old_counts.get(nm, 0) != 1:
            continue
        cands = by_name.get(nm, set())
        if len(cands) == 1 and (oid := next(iter(cands))) not in claimed and not platform.qq_of(oid):
            claimed.add(oid)
            _rewrite_group_user(chat, qq, oid)


def _merge_friend(openid: str, qq: str) -> float:
    platform.bind_user(openid, qq)
    old_chat = f"{OLD_PREFIX}{qq}"
    new_chat = f"{platform.platform_id(runtime.cfg)}:FriendMessage:{openid}"
    tr, accounts, max_time = runtime.transcript, set(platform._bot_accounts), 0.0
    for rowid, at, raw in tr.db.execute("SELECT rowid, time, data FROM msgs WHERE chat=?", (old_chat,)).fetchall():
        max_time = max(max_time, float(at))
        d = json.loads(raw)
        d["chat"] = new_chat
        if str(d.get("user_id") or "") in accounts:
            d.update(is_self=True, user_id="self")
        elif not d.get("is_self"):
            d["user_id"] = openid
        tr.db.execute("UPDATE msgs SET chat=?, data=? WHERE rowid=?", (new_chat, json.dumps(d, ensure_ascii=False), rowid))
    for table in ("meme_offers", "withdrawals"):
        cols = [r[1] for r in tr.db.execute(f"PRAGMA table_info({table})")]
        picks = ",".join("? as chat" if c == "chat" else c for c in cols)
        tr.db.execute(f"INSERT OR IGNORE INTO {table} SELECT {picks} FROM {table} WHERE chat=?", (new_chat, old_chat))
        tr.db.execute(f"DELETE FROM {table} WHERE chat=?", (old_chat,))
    tr.db.commit()
    tr.cache.pop(old_chat, None)
    tr.cache.pop(new_chat, None)

    if mdb := _memory_db():
        mdb.execute("UPDATE notes SET chat=? WHERE chat=?", (new_chat, old_chat))
        mdb.execute("UPDATE notes SET subject=? WHERE chat=? AND kind IN ('person','profile') AND subject=?", (openid, new_chat, qq))
        for nid, raw in mdb.execute("SELECT id, evidence FROM notes WHERE chat=? AND evidence!='[]'", (new_chat,)).fetchall():
            ev = json.loads(raw)
            for e in ev:
                if e.get("user_id") == qq:
                    e["user_id"] = openid
            mdb.execute("UPDATE notes SET evidence=? WHERE id=?", (json.dumps(ev, ensure_ascii=False), nid))
        for (key,) in mdb.execute("SELECT key FROM marks WHERE instr(key, ?) > 0", (old_chat,)).fetchall():
            kind, _, rest = key.partition(":")
            tail = rest[len(old_chat):] if rest.startswith(old_chat) else None
            if tail is None or (tail and not tail.startswith(":")):
                continue
            target = f"{kind}:{new_chat}{':' + openid if kind == 'profile' and tail == ':' + qq else tail}"
            if mdb.execute("SELECT 1 FROM marks WHERE key=?", (target,)).fetchone():
                mdb.execute("DELETE FROM marks WHERE key=?", (key,))
            else:
                mdb.execute("UPDATE marks SET key=? WHERE key=?", (target, key))
        mdb.commit()

    if ddb := _draw_db():
        ddb.execute("UPDATE draws SET session=?, user=? WHERE session=?", (new_chat, openid, old_chat))
    for name, table, col in (("turns.db", "turns", "chat"), ("archive.sqlite3", "items", "chat"), ("jobs.sqlite3", "jobs", "chat")):
        p = runtime.data_dir / name
        if p.is_file():
            with sqlite3.connect(p) as conn:
                conn.execute(f"UPDATE {table} SET {col}=? WHERE {col}=?", (new_chat, old_chat))
    _pending_friends.pop(qq, None)
    logger.info(f"[ling_core] 自动合并旧私聊：{qq} → {openid}")
    return max_time


def scan_all() -> None:
    _pending_groups.clear()
    _pending_friends.clear()
    if not enabled():
        return
    tr, prefix = runtime.transcript, platform.platform_id(runtime.cfg) + ":GroupMessage:"
    qq_names: dict[str, set[str]] = defaultdict(set)
    for oid in platform._groups.values():
        chat = prefix + oid
        old_u: dict[str, str] = {}
        for (raw,) in tr.db.execute("SELECT data FROM msgs WHERE chat=? ORDER BY time", (chat,)):
            d = json.loads(raw)
            uid, nm = str(d.get("user_id") or ""), str(d.get("name") or "")
            if uid.isdigit() and not d.get("is_self"):
                old_u[uid] = nm
                if nm and nm != "翎":
                    qq_names[uid].add(nm)
        if old_u:
            _pending_groups[chat] = old_u
            _match_group(chat)
    for (chat,) in tr.db.execute("SELECT DISTINCT chat FROM msgs WHERE chat LIKE ?", (OLD_PREFIX + "%",)):
        qq = chat.removeprefix(OLD_PREFIX)
        names = set(qq_names.get(qq, ()))
        for (raw,) in tr.db.execute("SELECT data FROM msgs WHERE chat=?", (chat,)):
            d = json.loads(raw)
            if not d.get("is_self") and str(d.get("user_id") or "") not in platform._bot_accounts:
                names.update(_names_of(d))
        _pending_friends[qq] = names
    rem_g = {platform.group_key(c): len(v) for c, v in _pending_groups.items() if v}
    if rem_g or _pending_friends:
        logger.info(f"[ling_core] 自动身份对齐待匹配：群 {rem_g}，旧私聊 {sorted(_pending_friends)}")


def on_group_msg(m: Msg) -> None:
    if enabled() and _pending_groups.get(m.chat) and not m.is_self and not platform.qq_of(m.user_id):
        _match_group(m.chat)


def on_private_msg(m: Msg) -> float:
    if not enabled() or not _pending_friends or m.is_self or platform.qq_of(m.user_id):
        return 0.0
    names = _names_of(m)
    if not names:
        return 0.0
    hits = [qq for qq, known in _pending_friends.items() if names & known]
    return _merge_friend(m.user_id, hits[0]) if len(hits) == 1 else 0.0


def bind_legacy_friend(openid: str, qq: str) -> float | None:
    if not enabled() or qq not in _pending_friends:
        return None
    return _merge_friend(openid, qq)
