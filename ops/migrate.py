"""只读迁移。用法：python ops/migrate.py all [旧 MaiBot/data] [新 ling_core 数据目录]。"""
import argparse
import json
import shutil
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
TZ = timezone(timedelta(hours=8))


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def rows(db, sql):
    cursor = db.execute(sql)
    names = [column[0] for column in cursor.description]
    return (dict(zip(names, row)) for row in cursor)


def mappings(db, platform):
    chats = {r["session_id"]: f"{platform}:GroupMessage:{r['group_id']}" if r["group_id"]
             else f"{platform}:FriendMessage:{r['user_id']}" for r in rows(db, "SELECT * FROM chat_sessions")}
    people = {r["person_id"]: str(r["user_id"]) for r in rows(db, "SELECT * FROM person_info")}
    return chats, people


def timestamp(value):
    if not value:
        return 0.0
    try:
        return float(value)
    except ValueError:
        date = datetime.fromisoformat(value)
        return (date if date.tzinfo else date.replace(tzinfo=TZ)).timestamp()


def gallery(old_data, new_data):
    source = old_data / "plugins/xk205e3n.ling-gallery/approved-gallery"
    stats = Counter({"迁入": 0})
    for path in source.rglob("*"):
        dest = new_data / "gallery" / path.relative_to(source)
        if path.is_dir():
            dest.mkdir(parents=True, exist_ok=True)
        elif dest.exists():
            stats["已有文件"] += 1
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
            stats["迁入"] += 1
    return stats


def style(old_data, new_data, chats):
    old = json.loads((old_data / "ling_group_style.json").read_text("utf-8"))
    path = new_data / "group_style.json"
    data = json.loads(path.read_text("utf-8")) if path.exists() else {**old, "rules": {}}
    stats = Counter({"迁入": 0})
    for key, rule in old["rules"].items():
        if key in data["rules"]:
            stats["已有编号"] += 1
        elif rule["session_id"] not in chats:
            stats["会话未映射"] += 1
            print(f"style #{key}：跳过未映射会话 {rule['session_id']}")
        else:
            data["rules"][key] = {**rule, "chat": chats[rule["session_id"]]}
            stats["迁入"] += 1
    data["next_id"] = max(data["next_id"], old["next_id"], max(map(int, data["rules"]), default=0) + 1)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    return stats


def _own_text(raw: bytes) -> str:
    import msgpack
    out = []
    for seg in msgpack.unpackb(raw, raw=False):
        if seg.get("type") == "text":
            out.append(seg["data"])
        elif seg.get("type") == "at":
            out.append("@" + (seg["data"].get("target_user_cardname") or seg["data"].get("target_user_nickname") or ""))
        elif seg.get("type") in ("image", "emoji"):
            out.append("[图片]" if seg["type"] == "image" else "[表情包]")
    return "".join(out).strip()


def transcript(old, new_data, chats, self_id, now, until=None):
    from ling_core.transcript import Msg, Transcript
    own_text = _own_text

    store = Transcript(new_data / "transcript.db")
    stats = Counter({"迁入": 0})
    with closing(store.db) as db, db:
        existing = set(db.execute("SELECT chat, msg_id FROM msgs"))
        for r in rows(old, "SELECT * FROM mai_messages"):
            at = timestamp(r["timestamp"])
            chat = chats.get(r["session_id"])
            key = (chat, str(r["message_id"]))
            if at < now - 30 * 86400:
                stats["超过30天"] += 1
            elif until and at >= until:          # 影子开始后旧翎的话不补，不然新翎的记录里会混进旧翎实际说的
                stats["晚于截止"] += 1
            elif chat is None:
                stats["会话未映射"] += 1
            else:
                me = str(r["user_id"]) == self_id
                # 旧翎自己的话从原文取：processed_plain_text 把被引用的那句也拼进去了（10-27 P4 发现）
                msg = Msg(chat, key[1], at, str(r["user_id"]), r["user_cardname"] or r["user_nickname"],
                          own_text(r["raw_content"]) if me else r["processed_plain_text"], is_self=me, reply_to=r["reply_to"], spoken_text="")
                if key not in existing:
                    db.execute("INSERT INTO msgs VALUES (?,?,?,?)", (chat, key[1], at, store._dump(msg)))
                    existing.add(key)
                    stats["迁入"] += 1
                elif me:
                    db.execute("UPDATE msgs SET data=? WHERE chat=? AND msg_id=?", (store._dump(msg), chat, key[1]))
                    stats["修正旧翎原话"] += 1
                else:
                    stats["已有消息"] += 1
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("block", choices=("gallery", "style", "transcript", "memory", "all"))
    parser.add_argument("--until", type=float, help="transcript 只补这个时间戳之前的（影子开始时间）")
    parser.add_argument("old_data", type=Path, nargs="?", default=Path("/opt/maibot/data"))
    parser.add_argument("new_data", type=Path, nargs="?", default=Path("/opt/ling-bot/root/data/plugin_data/ling_core"))
    parser.add_argument("--platform", default="napcat")
    parser.add_argument("--self-id", default="480125293")
    args = parser.parse_args()
    if args.block == "memory":
        parser.error("旧 MaiBot 记忆已停用导入；新记忆由当前聊天生成。")
    args.new_data.mkdir(parents=True, exist_ok=True)
    blocks = ("gallery", "style", "transcript") if args.block == "all" else (args.block,)
    for block in blocks:
        if block == "gallery":
            stats = gallery(args.old_data, args.new_data)
        else:
            with closing(readonly(args.old_data / "MaiBot.db")) as old:
                chats, people = mappings(old, args.platform)
                if block == "style":
                    stats = style(args.old_data, args.new_data, chats)
                elif block == "transcript":
                    stats = transcript(old, args.new_data, chats, args.self_id, time.time(), args.until)
        reasons = "，".join(f"{k} {v}" for k, v in stats.items() if k != "迁入") or "无"
        print(f"{block}：迁入 {stats['迁入']}，跳过 {sum(stats.values()) - stats['迁入']}（{reasons}）")
    if args.block == "all":
        print("还需另跑：ops/migrate_stickers.py 和 ops/migrate_image_labels.py，参数同为旧、新数据目录。")


if __name__ == "__main__":
    main()
