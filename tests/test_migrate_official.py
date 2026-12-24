"""NapCat 时代的记录搬到官方通道：去重、身份对齐、各库聊天键改写。全部用临时目录里的假数据。"""
import importlib.util
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "migrate_official", Path(__file__).resolve().parents[1] / "ops/migrate_official.py")
mig = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mig)

GROUP, OFFICIAL = "napcat:GroupMessage:123", "qqbot:GroupMessage:OID"
PRIVATE, PRIVATE_NEW = "napcat:FriendMessage:9", "qqbot:FriendMessage:OWN"
OTHER = "napcat:GroupMessage:999"


def msg(chat, mid, at, uid, name, text, is_self=False, **extra):
    return json.dumps({"chat": chat, "msg_id": mid, "time": at, "user_id": uid, "name": name, "text": text, "is_self": is_self, **extra},
                      ensure_ascii=False)


def build(root):
    """两条通道同时在录的场景：旧记录存群名片，官方通道那几天存的是 QQ 昵称。"""
    db = sqlite3.connect(root / "transcript.db")
    db.executescript("""
        create table msgs (chat text, msg_id text, time real, data text);
        create table meme_offers (chat text primary key, at real, msg_id text);
        create table withdrawals (chat text, msg_id text, primary key(chat,msg_id));
    """)
    db.executemany("insert into msgs values (?,?,?,?)", [
        (GROUP, "1", 100, msg(GROUP, "1", 100, "1", "群友甲", "地震啊")),
        (GROUP, "2", 101, msg(GROUP, "2", 101, "2", "管理员", "啊对")),
        (GROUP, "3", 102, msg(GROUP, "3", 102, "1", "群友甲", "[图片：描述A]", images=["/img/a.jpg"])),
        (GROUP, "4", 103, msg(GROUP, "4", 103, "self", "翎", "啧，在呢", True)),
        (GROUP, "5", 104, msg(GROUP, "5", 104, "2", "管理员", "6")),
        (GROUP, "6", 200, msg(GROUP, "6", 200, "3", "群友丙", "早")),
        (GROUP, "7", 50, msg(GROUP, "7", 50, "5", "隐身人", "以前说过话")),
        (GROUP, "b1", 210, msg(GROUP, "b1", 210, "555", "翎", "官方机器人那几天发的测试消息")),
        (OFFICIAL, "N1", 100.3, msg(OFFICIAL, "N1", 100.3, "A", "Dave", "地震啊")),
        (OFFICIAL, "N2", 101.2, msg(OFFICIAL, "N2", 101.2, "B", "管理员", "啊对")),
        (OFFICIAL, "N3", 102.4, msg(OFFICIAL, "N3", 102.4, "A", "Dave", "[图片：描述B]")),
        (OFFICIAL, "N4", 103.3, msg(OFFICIAL, "N4", 103.3, "BOT", "翎", "啧，在呢")),
        (OFFICIAL, "N5", 104.1, msg(OFFICIAL, "N5", 104.1, "B", "管理员", "6")),
        (OFFICIAL, "N6", 150, msg(OFFICIAL, "N6", 150, "A", "Dave", "后来才说的")),
        (OFFICIAL, "N7", 300, msg(OFFICIAL, "N7", 300, "C", "群友丙", "新来的")),
        (OFFICIAL, "N8", 301, msg(OFFICIAL, "N8", 301, "D", "路人", "谁")),
        (OFFICIAL, "N9", 302, msg(OFFICIAL, "N9", 302, "BOT", "翎", "旧通道没记到的一句")),
        (PRIVATE, "p1", 10, msg(PRIVATE, "p1", 10, "9", "主人", "在吗")),
        (PRIVATE, "p2", 11, msg(PRIVATE, "p2", 11, "self", "翎", "在", True)),
        (OTHER, "x1", 50, msg(OTHER, "x1", 50, "8", "别人", "别的群")),
    ])
    db.executemany("insert into meme_offers values (?,?,?)", [(GROUP, 100, "1"), (OFFICIAL, 300, "N7")])
    db.executemany("insert into withdrawals values (?,?)", [(GROUP, "3"), (OFFICIAL, "N1")])
    db.commit()
    db.close()

    db = sqlite3.connect(root / "turns.db")
    db.execute("create table turns (chat text, started real, data text)")
    db.executemany("insert into turns values (?,?,?)", [(GROUP, 1, "{}"), (OFFICIAL, 2, "{}"), (OTHER, 3, "{}")])
    db.commit()
    db.close()

    db = sqlite3.connect(root / "memory.sqlite3")
    db.executescript("""
        create table notes (id integer primary key, kind text, subject text, chat text, text text, time real,
                            source text, active integer default 1, evidence text not null default '[]');
        create table marks (key text primary key, value text);
    """)
    evidence = json.dumps([{"msg_id": "1", "user_id": "1", "time": 100, "quote": "地震啊"}])
    db.executemany("insert into notes (id, kind, subject, chat, text, time, source, evidence) values (?,?,?,?,?,?,?,?)", [
        (1, "person", "1", GROUP, "住在地震带", 100, "", evidence),
        (2, "event", "", GROUP, "群里聊地震", 101, "101..102", "[]"),
        (3, "person", "77", GROUP, "没对上身份的人", 102, "", "[]"),
        (4, "event", "", OFFICIAL, "重合期官方通道自己也整理的", 150, "", "[]"),
        (5, "event", "", OFFICIAL, "NapCat 断了以后的事", 310, "", "[]"),
        (6, "person", "8", OTHER, "别的群", 50, "", "[]"),
        (7, "person", "5", GROUP, "隐身人的笔记", 50, "", "[]"),
    ])
    db.executemany("insert into marks values (?,?)", [
        ("digest:" + GROUP, "200"), ("digest:" + OFFICIAL, "302"),
        ("digest-cursor:" + GROUP, "[200, \"6\"]"), ("digest-cursor:" + OFFICIAL, "[302, \"N9\"]"),
        ("digest-rejected:" + GROUP + ":5:6", "{}"),
        ("profile:" + GROUP + ":1", "1790000000"), ("profile:" + GROUP + ":77", "1790000000"),
        ("profile:" + GROUP + ":5", "1790000000"),
        ("profile:" + OTHER + ":8", "1"), ("digest:" + PRIVATE, "11"), ("self:until", "0")])
    db.commit()
    db.close()

    db = sqlite3.connect(root / "archive.sqlite3")
    db.execute("create table items (id integer primary key, area text, chat text, path text, requester text)")
    db.execute("insert into items values (1,'fav',?,'a.png','1')", (GROUP,))
    db.commit()
    db.close()
    (root / "draw").mkdir()
    db = sqlite3.connect(root / "draw" / "draws.sqlite3")
    db.execute("create table draws (id integer primary key, session text, user text)")
    db.execute("insert into draws values (1,?,'1')", (GROUP,))
    db.commit()
    db.close()

    (root / "group_style.json").write_text(json.dumps({"next_id": 3, "rules": {
        "1": {"id": "1", "session_id": "abc", "chat": GROUP, "requester_id": "1", "rule": "少说行行行", "status": "active"},
        "2": {"id": "2", "session_id": "def", "chat": OTHER, "rule": "别的群", "status": "active"}}}), "utf-8")
    (root / "context_reviews.json").write_bytes(json.dumps(
        {GROUP: {"message": {"1": {"summary": "旧", "sha256": "a"}}}, OFFICIAL: {"message": {"N7": {"summary": "新", "sha256": "b"}}}},
        ensure_ascii=False, indent=2).replace("\n", "\r\n").encode("utf-8"))     # Windows 上的工具写的：缩进 2、CRLF
    (root / "official_map.json").write_text(json.dumps(
        {"groups": {"123": "OID"}, "users": {"OWN": "9"}, "bot_accounts": ["555"]}), "utf-8")


def snapshot(root):
    out = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            db = sqlite3.connect(path)
            try:
                out[str(path.relative_to(root))] = db.execute("select name from sqlite_master where type='table'").fetchall() + [
                    (table, rows) for (table,) in db.execute("select name from sqlite_master where type='table'")
                    for rows in db.execute(f'select * from "{table}"').fetchall()]
            except sqlite3.DatabaseError:
                out[str(path.relative_to(root))] = path.read_bytes()
            db.close()
    return out


class MigrateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "data"
        self.root.mkdir()
        build(self.root)

    def rows(self, chat):
        db = sqlite3.connect(self.root / "transcript.db")
        self.addCleanup(db.close)
        return {mid: json.loads(data) for c, mid, data in db.execute("select chat, msg_id, data from msgs where chat=?", (chat,))}

    def test_dry_run_changes_nothing(self):
        before = snapshot(self.root)
        summary = mig.migrate(self.root, apply=False)
        self.assertEqual(len(summary), 2)
        self.assertEqual(snapshot(self.root), before)

    def test_records_move_deduplicate_and_keep_people(self):
        mig.migrate(self.root, apply=True)
        rows = self.rows(OFFICIAL)
        # 重合期两条通道各一份的 5 条删掉新侧；旧记录 6 条 + 新通道独有的 4 条
        self.assertEqual(sorted(rows), ["1", "2", "3", "4", "5", "6", "7", "N6", "N7", "N8", "N9", "b1"])
        self.assertEqual(self.rows(GROUP), {})
        self.assertEqual({mid: rows[mid]["user_id"] for mid in "123456"}, {"1": "A", "2": "B", "3": "A", "4": "self", "5": "B", "6": "C"})
        self.assertTrue(all(m["chat"] == OFFICIAL for m in rows.values()))
        self.assertEqual((rows["N6"]["name"], rows["N6"]["nick"]), ("群友甲", "Dave"))   # 换回群名片，昵称另存
        self.assertEqual((rows["N9"]["is_self"], rows["N9"]["user_id"]), (True, "self"))         # 她那个号说的话算她说的
        self.assertEqual(rows["N8"]["user_id"], "D")                                               # 新来的人保持身份 ID
        self.assertTrue(rows["3"]["images"])                                                       # 其余字段原样
        self.assertEqual((rows["b1"]["is_self"], rows["b1"]["user_id"]), (True, "self"))          # 官方机器人那个号发的测试消息算她说的
        self.assertEqual(rows["7"]["user_id"], "5")                                               # 当时还没在官方通道说过话的人，先留着 QQ 号

        db = sqlite3.connect(self.root / "transcript.db")
        self.addCleanup(db.close)
        self.assertEqual(db.execute("select chat, msg_id from withdrawals order by 1").fetchall(), [(OFFICIAL, "3")])
        self.assertEqual(db.execute("select chat from meme_offers").fetchall(), [(OFFICIAL,)])
        turns = sqlite3.connect(self.root / "turns.db")
        self.addCleanup(turns.close)
        self.assertEqual(turns.execute("select chat from turns order by started").fetchall(), [(OFFICIAL,), (OFFICIAL,), (OTHER,)])

    def test_memory_habits_and_archives_follow(self):
        mig.migrate(self.root, apply=True)
        db = sqlite3.connect(self.root / "memory.sqlite3")
        self.addCleanup(db.close)
        notes = {r[0]: r[1:] for r in db.execute("select id, chat, subject, active from notes")}
        self.assertEqual(notes[1], (OFFICIAL, "A", 1))      # 人物笔记跟着人走
        self.assertEqual(notes[3], (OFFICIAL, "77", 1))     # 没对上身份的原样保留
        self.assertEqual(notes[4], (OFFICIAL, "", 0))       # 重合期官方通道自己整理的那份停用
        self.assertEqual(notes[5], (OFFICIAL, "", 1))
        self.assertEqual(notes[6], (OTHER, "8", 1))
        self.assertEqual(json.loads(db.execute("select evidence from notes where id=1").fetchone()[0])[0]["user_id"], "A")
        keys = sorted(r[0] for r in db.execute("select key from marks"))
        self.assertEqual(keys, sorted([
            "digest:" + OFFICIAL, "digest-cursor:" + OFFICIAL,                 # 新通道已有的断点保留，旧键删掉
            "digest-rejected:" + OFFICIAL + ":5:6",
            "profile:" + OFFICIAL + ":A", "profile:" + GROUP + ":77",          # 对上身份的印象换键，没对上的不动
            "profile:" + GROUP + ":5",
            "profile:" + OTHER + ":8", "self:until",
            "digest:qqbot:FriendMessage:OWN",                                 # 管理员私聊：新通道没有断点，直接换键
        ]))

        style = json.loads((self.root / "group_style.json").read_text("utf-8"))["rules"]
        self.assertEqual((style["1"]["chat"], style["1"]["session_id"], style["1"]["requester_id"]), (OFFICIAL, OFFICIAL, "A"))
        self.assertEqual(style["2"]["chat"], OTHER)
        raw = (self.root / "context_reviews.json").read_bytes()
        reviews = json.loads(raw)
        self.assertEqual(sorted(reviews), [OFFICIAL])
        self.assertEqual(sorted(reviews[OFFICIAL]["message"]), ["1", "N7"])
        self.assertTrue(raw.startswith(b'{\r\n  "' + OFFICIAL.encode() + b'": {\r\n    "message"'))   # 沿用原来的缩进和换行
        self.assertEqual(json.loads((self.root / "group_style.json").read_bytes())["next_id"], 3)
        for name, query in (("archive.sqlite3", "select chat, requester from items"), ("draw/draws.sqlite3", "select session, user from draws")):
            db = sqlite3.connect(self.root / name)
            self.addCleanup(db.close)
            self.assertEqual(db.execute(query).fetchone(), (OFFICIAL, "A"))

    def test_people_who_speak_later_are_bridged_on_the_next_run(self):
        mig.migrate(self.root, apply=True)
        db = sqlite3.connect(self.root / "transcript.db")
        db.execute("insert into msgs values (?,?,?,?)", (OFFICIAL, "N10", 500, msg(OFFICIAL, "N10", 500, "E", "隐身人", "现在才说话")))
        db.commit()
        db.close()
        summary = {item["new"]: item for item in mig.migrate(self.root, apply=True)}
        self.assertEqual(summary[OFFICIAL]["mapping"]["5"], "E")
        self.assertEqual(self.rows(OFFICIAL)["7"]["user_id"], "E")          # 旧记录换成身份 ID
        memory = sqlite3.connect(self.root / "memory.sqlite3")
        self.addCleanup(memory.close)
        self.assertEqual(memory.execute("select subject from notes where id=7").fetchone()[0], "E")      # 笔记跟着人走
        self.assertIn("profile:" + OFFICIAL + ":E", [r[0] for r in memory.execute("select key from marks")])

    def test_admin_private_chat_moves_too(self):
        mig.migrate(self.root, apply=True)
        rows = self.rows(PRIVATE_NEW)
        self.assertEqual((rows["p1"]["user_id"], rows["p1"]["is_self"], rows["p2"]["is_self"]), ("OWN", False, True))   # 管理员说的不算她说的
        self.assertEqual(self.rows(PRIVATE), {})

    def test_rerunning_is_a_no_op(self):
        mig.migrate(self.root, apply=True)
        before = snapshot(self.root)
        self.assertEqual([item["moved"] for item in mig.migrate(self.root, apply=True)], [0, 0])
        self.assertEqual(snapshot(self.root), before)


class TwinTests(unittest.TestCase):
    def row(self, at, uid, name, text, is_self=False, rowid=0):
        data = {"user_id": uid, "name": name, "text": text, "is_self": is_self}
        return mig.Row(rowid, str(rowid), at, data)

    def test_nearest_in_time_is_not_enough_when_messages_are_dense(self):
        # 两人前后脚说话：只按最近时间会把 Dave 的「什么东西」配给翎，必须按同一句话配。
        old = [self.row(100, "1", "群友甲", "什么东西", rowid=1), self.row(100.9, "self", "翎", "凌晨三点多被晃醒", True, rowid=2)]
        new = [self.row(100.2, "A", "Dave", "什么东西", rowid=9), self.row(100.8, "BOT", "翎", "凌晨三点多被晃醒", rowid=10)]
        gone, mapping = mig.twins(old, new, {}, True)
        self.assertEqual(sorted(n.rowid for n in gone), [9, 10])
        self.assertEqual(mapping, {"1": "A"})

    def test_when_names_differ_short_text_needs_tight_timing_and_media_needs_isolation(self):
        # 旧记录是群名片、新记录是 QQ 昵称，名字对不上：只剩原话和时间可依据。
        old = [self.row(100, "1", "甲甲甲", "好"), self.row(110, "2", "乙乙乙", "[图片：旧描述]")]
        new = [self.row(101.4, "A", "AAA", "好", rowid=9), self.row(110.3, "B", "BBB", "[图片：新描述]", rowid=10),
               self.row(105, "C", "CCC", "?", rowid=11)]
        gone, mapping = mig.twins(old, new, {}, True)
        self.assertEqual([n.rowid for n in gone], [10])      # 一个字的「好」隔了 1.4 秒不算同一条；图片半秒内两边各一条，是同一条
        self.assertEqual(mapping, {"2": "B"})

    def test_same_name_within_three_seconds_is_the_same_message(self):
        old = [self.row(100, "1", "甲", "好")]
        new = [self.row(101.4, "A", "甲", "好", rowid=9)]
        gone, mapping = mig.twins(old, new, {}, True)
        self.assertEqual(([n.rowid for n in gone], mapping), ([9], {"1": "A"}))

    def test_ambiguous_names_are_not_bridged(self):
        old = [self.row(100, "1", "同名", "早"), self.row(101, "2", "同名", "晚")]
        new = [self.row(300, "A", "同名", "后来才说的")]
        self.assertEqual(mig.twins(old, new, {}, True), ([], {}))

    def test_known_identity_wins_and_is_never_contradicted(self):
        old = [self.row(100, "9", "管理员", "一句话说的字数够长")]
        new = [self.row(100.2, "OWN", "管理员", "一句话说的字数够长", rowid=9)]
        gone, mapping = mig.twins(old, new, {"9": "OWN"}, False)
        self.assertEqual(([n.rowid for n in gone], mapping), ([9], {"9": "OWN"}))


if __name__ == "__main__":
    unittest.main()
