"""把 NapCat 时代的聊天记录搬到 QQ 官方机器人名下。

官方只给群和人的身份 ID，拿不到群号和 QQ 号。这里按 official_map.json 的映射，把旧聊天键
napcat:GroupMessage:群号 改写成 qqbot:GroupMessage:群ID，记忆、说话习惯、存档、画图记录
跟着走；管理员的私聊同理（napcat:FriendMessage:QQ号 → qqbot:FriendMessage:身份ID）。

两条通道同时在录的那几天，同一条消息各存了一份，搬之前要去重。不能只按时间：群里消息密
的时候，最近的那条不一定是同一条。先按「同一句话、相差不到 3 秒」配对，从配对里学出旧 QQ
号对应哪个身份 ID，再用身份去配剩下的。群名片和 QQ 昵称不同的人（旧记录存群名片，官方
通道那几天存的是昵称）也是这样对上的，人物记忆才能跟着人走。

映射文件 official_map.json 里可以有 bot_accounts：旧通道看来是「另一个叫翎的群友」、其实是翎自己发的
那几个号（NapCat 登录的号、官方机器人的号），它们的发言归到她名下。

先停 ling-bot 再跑。默认只预演，加 --apply 才改。
用法：/opt/ling-bot/.venv/bin/python ops/migrate_official.py [--apply] [--data DIR]
新群用 /绑定群 登记之后要再跑一次：只搬还没搬的，可以重复跑。过几天再跑一遍有用：群里的人
陆续说话之后，按最近用的群名片还能把剩下的人对上，人物记忆跟着补回去。
"""
import argparse
import json
import sqlite3
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from pathlib import Path

OLD, NEW = "napcat", "qqbot"
TWIN_WINDOW = 3.0     # 两条通道收到同一条消息，实测相差 0.1 到 1.2 秒，最多留到 3 秒
SHORT = 4             # 不到这么长的同一句话，要两边时间贴得很近才算同一条（「6」「？」谁都会发）
TIGHT = 0.6
STORES = ("transcript.db", "turns.db", "memory.sqlite3", "archive.sqlite3", "jobs.sqlite3",
          "stickers.sqlite3", "gallery.sqlite3", "draw/draws.sqlite3")
CHAT_COLUMNS, USER_COLUMNS = ("chat", "session"), ("user", "requester")
DEFAULT_DATA = Path(__file__).resolve().parents[1] / "data/plugin_data/ling_core"


class Row:
    __slots__ = ("rowid", "mid", "time", "uid", "name", "is_self", "text", "data")

    def __init__(self, rowid, mid, at, data):
        self.rowid, self.mid, self.time, self.data = rowid, mid, at, data
        self.uid, self.name, self.is_self = str(data.get("user_id") or ""), str(data.get("name") or ""), bool(data.get("is_self"))
        self.text = data.get("text") or ""


def twins(old, new, known, group):
    """找出两条通道各存一份的消息。返回 (新侧要删的记录, {旧 QQ 号: 身份 ID})。"""
    times = [o.time for o in old]
    used, taken, gone = set(), set(), []
    votes = defaultdict(Counter)

    def near(at, window):
        return [old[i] for i in range(bisect_left(times, at - window), bisect_right(times, at + window))
                if old[i].rowid not in used]

    def take(n, o):
        used.add(o.rowid)
        taken.add(n.rowid)
        gone.append(n)
        if group and not n.is_self and not o.is_self:
            votes[o.uid][n.uid] += 1

    def learned():
        # 一个 QQ 号只认一个身份 ID，反过来也是；学到的不能和已知的（管理员）打架。
        mapping = dict(known)
        wanted = [(q, next(iter(c))) for q, c in votes.items() if len(c) == 1]
        claimed = Counter(v for _, v in wanted)
        mapping.update((q, v) for q, v in wanted if claimed[v] == 1 and mapping.get(q, v) == v and v not in mapping.values())
        return mapping

    def closest(n, window, candidates):
        return min((o for o in candidates if abs(o.time - n.time) <= window), key=lambda o: abs(o.time - n.time), default=None)

    def alike(o, n, mapping):
        return n.name == "翎" if o.is_self else n.uid == mapping.get(o.uid) or o.name == n.name   # 旧通道是她发的，新通道里是「翎」这个号说的

    cut = old[-1].time + TWIN_WINDOW if old else 0.0
    overlap = [n for n in new if not n.is_self and n.time <= cut]

    by_text = defaultdict(list)
    for o in old:
        if o.text:
            by_text[o.text].append(o)
    for n in overlap:                                   # 第一遍：同一句话
        if pick := closest(n, TWIN_WINDOW if len(n.text) >= SHORT else TIGHT,
                           (o for o in by_text.get(n.text, ()) if o.rowid not in used)):
            take(n, pick)

    for n in overlap:                                   # 第二遍：对上了身份，或群名片相同（图片两边的描述各写各的，文字对不上）
        if n.rowid not in taken and (pick := closest(n, TWIN_WINDOW, (o for o in near(n.time, TWIN_WINDOW) if alike(o, n, learned())))):
            take(n, pick)

    for n in overlap:                                   # 第三遍：半秒内两边各只剩一条，就是同一条
        if n.rowid in taken:
            continue
        around = near(n.time, TIGHT)
        if len(around) == 1 and not any(m.rowid not in taken and abs(around[0].time - m.time) <= TIGHT for m in overlap if m is not n):
            take(n, around[0])

    mapping = learned()
    if group:                                           # NapCat 断了以后才说话的人：群名片和旧记录里唯一对得上
        old_names, new_names = defaultdict(set), defaultdict(set)
        for o in old:
            if not o.is_self and o.name:
                old_names[o.name].add(o.uid)
        for n in new:
            if not n.is_self and n.name and n.name != "翎":
                new_names[n.name].add(n.uid)
        for name, ids in new_names.items():
            qs = old_names.get(name, ())
            if len(ids) == 1 and len(qs) == 1:
                q, v = next(iter(qs)), next(iter(ids))
                if mapping.get(q, v) == v and v not in mapping.values():
                    mapping[q] = v
    return gone, mapping


def retitle(db, table, column, old, new):
    """整列改写聊天键。主键里有这一列的表（新侧可能已经有同一行）先复制再删、保留新侧的；
    其余表直接改。不能一律复制：自带主键的表复制出来的行会和自己冲突，被跳过后旧行又被删掉。"""
    info = list(db.execute(f'pragma table_info("{table}")'))
    names = [r[1] for r in info]
    if column not in names:
        return 0
    if not any(r[5] and r[1] == column for r in info):
        return db.execute(f'update "{table}" set "{column}"=? where "{column}"=?', (new, old)).rowcount
    picks = ",".join(f'? as "{c}"' if c == column else f'"{c}"' for c in names)
    moved = db.execute(f'insert or ignore into "{table}" select {picks} from "{table}" where "{column}"=?', (new, old)).rowcount
    db.execute(f'delete from "{table}" where "{column}"=?', (old,))
    return moved


def dump(data):
    return json.dumps(data, ensure_ascii=False)


def move_transcript(db, pairs, accounts):
    """聊天记录：去重，旧记录换到新聊天键下，人换成对上的身份 ID。"""
    summary = []
    for old, new, group, known in pairs:
        rows = lambda chat: [Row(r[0], r[1], r[2], json.loads(r[3])) for r in db.execute(
            "select rowid, msg_id, time, data from msgs where chat=? order by time", (chat,))]
        old_rows, new_rows = rows(old), rows(new)
        gone, mapping = twins(old_rows, new_rows, known, group)
        gone_ids = {n.rowid for n in gone}
        card = {o.uid: o.name for o in old_rows if not o.is_self}     # 这个人在旧记录里最后的群名片
        db.executemany("delete from msgs where rowid=?", [(i,) for i in gone_ids])
        for table in ("meme_offers", "withdrawals"):
            db.executemany(f'delete from "{table}" where chat=? and msg_id=?', [(new, n.mid) for n in gone])
        for o in old_rows:
            o.data["chat"] = new
            if o.uid in accounts:                      # 旧通道看来是别的群友，其实是她自己那几个号发的
                o.data.update(is_self=True, user_id="self")
            elif not o.is_self:
                o.data["user_id"] = mapping.get(o.uid, o.uid)
            db.execute("update msgs set chat=?, data=? where rowid=?", (new, dump(o.data), o.rowid))
        reverse = {v: k for k, v in mapping.items()}
        fixed = 0
        for n in new_rows:      # 留下的新记录：名字换回群名片；旧通道没记到的、她那个号说的话算她说的
            if n.rowid in gone_ids or n.is_self:
                continue
            if n.name == "翎":
                n.data.update(is_self=True, user_id="self")
            elif group and n.uid in reverse and card.get(reverse[n.uid], n.name) != n.name:
                n.data.setdefault("nick", n.name)
                n.data["name"] = card[reverse[n.uid]]
            else:
                continue
            db.execute("update msgs set data=? where rowid=?", (dump(n.data), n.rowid))
            fixed += 1
        for table in ("meme_offers", "withdrawals"):
            retitle(db, table, "chat", old, new)
        summary.append({"old": old, "new": new, "group": group, "mapping": mapping,
                        "cut": old_rows[-1].time + TWIN_WINDOW if old_rows else 0.0, "moved": len(old_rows), "twins": len(gone), "fixed": fixed,
                        "people": {o.uid for o in old_rows if not o.is_self and o.uid not in accounts}})
    return summary


def bridge(db, summary, accounts):
    """旧记录（QQ 号）和新记录（身份 ID）已经在同一个聊天下：按最近用的名字把还没对上的人对上。
    只认两边都唯一的群名片（新记录的 QQ 昵称也算），有重名就不猜。"""
    for item in summary:
        if not item["group"]:
            continue
        latest = {}
        for rowid, raw in db.execute("select rowid, data from msgs where chat=? order by time", (item["new"],)):
            d = json.loads(raw)
            if d.get("user_id") == "self":
                continue
            if d.get("user_id") in accounts and not d.get("is_self"):   # 旧通道看来是别的群友，其实是她自己发的
                d.update(is_self=True, user_id="self")
                db.execute("update msgs set data=? where rowid=?", (dump(d), rowid))
                continue
            latest[d.get("user_id") or ""] = (d.get("name") or "", d.get("nick") or "")
        old_side = {u: names[0] for u, names in latest.items() if u.isdigit() and u not in item["mapping"]}
        by_name = defaultdict(set)
        for u, names in latest.items():
            if not u.isdigit():                      # 身份 ID 不是纯数字，旧记录里的 QQ 号是
                for name in set(names) - {""}:
                    by_name[name].add(u)
        claimed = set(item["mapping"].values())
        for q, name in old_side.items():
            ids = by_name.get(name, ())
            if name == "翎" or len(ids) != 1 or next(iter(ids)) in claimed or sum(n == name for n in old_side.values()) != 1:
                continue
            item["mapping"][q] = v = next(iter(ids))
            claimed.add(v)
            for rowid, raw in db.execute("select rowid, data from msgs where chat=? and json_extract(data,'$.user_id')=?",
                                         (item["new"], q)).fetchall():
                db.execute("update msgs set data=? where rowid=?", (dump({**json.loads(raw), "user_id": v}), rowid))


def move_memory(db, summary):
    for item in summary:
        old, new, mapping = item["old"], item["new"], item["mapping"]
        if item["cut"]:
            # 官方通道给重合期那几份也整理过记忆，旧笔记已经写过同样的事。必须在搬旧笔记之前做，
            # 不然刚搬过来的旧记忆也在这个范围里，会被一起停用。
            db.execute("update notes set active=0 where chat=? and time<=?", (new, item["cut"]))
        retitle(db, "notes", "chat", old, new)
        for q, v in mapping.items():
            db.execute("update notes set subject=? where chat=? and kind in ('person','profile') and subject=?", (v, new, q))
        for note_id, raw in db.execute("select id, evidence from notes where chat=? and evidence!='[]'", (new,)).fetchall():
            evidence = json.loads(raw)
            for e in evidence:
                e["user_id"] = mapping.get(e.get("user_id"), e.get("user_id"))
            db.execute("update notes set evidence=? where id=?", (dump(evidence), note_id))
        for (key,) in db.execute("select key from marks where instr(key, ?) > 0", (old,)).fetchall():
            kind, _, rest = key.partition(":")
            tail = rest[len(old):] if rest.startswith(old) else None
            if tail is None or tail and not tail.startswith(":"):
                continue
            if kind == "profile":
                if tail[1:] not in mapping:
                    continue                 # 这个人没对上身份，旧印象留着
                tail = ":" + mapping[tail[1:]]
            target = f"{kind}:{new}{tail}"
            if db.execute("select 1 from marks where key=?", (target,)).fetchone():
                db.execute("delete from marks where key=?", (key,))   # 新通道已经有断点（时间更靠后），旧的不要了
            else:
                db.execute("update marks set key=? where key=?", (target, key))


def write_json(path, value):
    """沿用文件原来的排版：群习惯是插件写的（缩进 1、LF），核对摘要是 Windows 上的工具写的（缩进 2、CRLF）。"""
    old = path.read_bytes().decode("utf-8") if path.exists() else ""    # 按字节读：文本模式会把 CRLF 读成 LF，看不出原来的换行
    lines = old.lstrip().split("\n")
    layout = {"indent": len(lines[1]) - len(lines[1].lstrip())} if len(lines) > 1 else {"separators": (",", ":")}
    with path.open("w", encoding="utf-8", newline="\r\n" if "\r\n" in old else "\n") as f:
        f.write(json.dumps(value, ensure_ascii=False, **layout))


def migrate(data: Path, apply: bool) -> list[dict]:
    maps = json.loads((data / "official_map.json").read_text("utf-8"))
    people = {qq: oid for oid, qq in maps.get("users", {}).items()}
    accounts = set(maps.get("bot_accounts", []))
    pairs = [(f"{OLD}:GroupMessage:{no}", f"{NEW}:GroupMessage:{oid}", True, people) for no, oid in maps.get("groups", {}).items()]
    pairs += [(f"{OLD}:FriendMessage:{qq}", f"{NEW}:FriendMessage:{oid}", False, {qq: oid}) for qq, oid in people.items()]
    dbs = {}

    def use(name):
        if name not in dbs:
            dbs[name] = sqlite3.connect(data / name)
        return dbs[name]

    summary = move_transcript(use("transcript.db"), pairs, accounts)
    bridge(use("transcript.db"), summary, accounts)
    move_memory(use("memory.sqlite3"), summary)
    for name in STORES:
        if name in ("transcript.db", "memory.sqlite3") or not (data / name).exists():
            continue
        db = use(name)
        for (table,) in db.execute("select name from sqlite_master where type='table'").fetchall():
            names = [r[1] for r in db.execute(f'pragma table_info("{table}")')]
            for column in names:
                if column in CHAT_COLUMNS:
                    for old, new, _, _ in pairs:
                        retitle(db, table, column, old, new)
                elif column in USER_COLUMNS:
                    scope = next((f' and "{c}"=?' for c in CHAT_COLUMNS if c in names), "")
                    for item in summary:
                        for q, v in item["mapping"].items():
                            db.execute(f'update "{table}" set "{column}"=? where "{column}"=?{scope}', (v, q, item["new"]) if scope else (v, q))

    style_file, review_file = data / "group_style.json", data / "context_reviews.json"
    style = json.loads(style_file.read_text("utf-8")) if style_file.exists() else {"rules": {}}
    by_old = {item["old"]: item for item in summary}
    for rule in style["rules"].values():
        if (item := by_old.get(rule.get("chat"))) and rule["chat"].startswith(OLD + ":"):
            rule["chat"] = rule["session_id"] = item["new"]
            if rule.get("requester_id"):
                rule["requester_id"] = item["mapping"].get(rule["requester_id"], rule["requester_id"])
    reviews = json.loads(review_file.read_text("utf-8")) if review_file.exists() else {}
    for item in summary:
        if item["old"] in reviews:            # 两边的核对摘要按类别合并（消息、习惯各一张表），同一编号以新通道的为准
            merged = {kind: dict(items) for kind, items in reviews[item["old"]].items()}
            for kind, items in reviews.get(item["new"], {}).items():
                merged.setdefault(kind, {}).update(items)
            reviews[item["new"]] = merged
            del reviews[item["old"]]
    for db in dbs.values():
        db.commit() if apply else db.rollback()
        db.close()
    if apply:
        write_json(style_file, style)
        write_json(review_file, reviews)
    return summary


def main():
    parser = argparse.ArgumentParser(description="把 NapCat 时代的聊天记录搬到 QQ 官方机器人名下")
    parser.add_argument("--apply", action="store_true", help="真的改；不加只预演")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA, help="ling_core 的数据目录")
    args = parser.parse_args()
    for item in migrate(args.data, args.apply):
        lost = sorted(item["people"] - set(item["mapping"]))
        print(f"{item['old']} → {item['new']}\n"
              f"  旧记录 {item['moved']} 条搬过去；两条通道重复的 {item['twins']} 条删掉新侧；\n"
              f"  对上身份 {len(item['people'] & set(item['mapping']))} 人"
              + (f"，没对上 {len(lost)} 人：{'、'.join(lost)}" if lost else "")
              + f"；改了名字或归属的新记录 {item['fixed']} 条")


if __name__ == "__main__":
    main()
