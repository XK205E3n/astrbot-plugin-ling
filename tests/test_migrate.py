"""旧数据迁移：临时旧库、重复运行、时间边界和目标格式，不联网。"""
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import msgpack

from ops import migrate as m


class MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.old = Path(tmp.name) / "old"
        self.new = Path(tmp.name) / "new"
        (self.old / "a-memorix/metadata").mkdir(parents=True)
        self.new.mkdir()
        self.db = sqlite3.connect(self.old / "MaiBot.db")
        self.addCleanup(self.db.close)
        self.db.executescript('''CREATE TABLE chat_sessions (session_id, user_id, group_id, platform);
            INSERT INTO chat_sessions VALUES ('g',NULL,'123','qq'),('g2',NULL,'123','qq'),('p','456',NULL,'qq');
            CREATE TABLE person_info (person_id,user_id); INSERT INTO person_info VALUES ('person','456');
            CREATE TABLE mai_messages (message_id,timestamp,user_id,user_nickname,user_cardname,
                session_id,reply_to,processed_plain_text,raw_content);''')
        self.chats, self.people = m.mappings(self.db, "napcat")

    def read_new(self, file, sql):
        with closing(sqlite3.connect(self.new / file)) as db:
            return db.execute(sql).fetchall()

    def test_mapping(self):
        chats, people = m.mappings(self.db, "custom")
        self.assertEqual(chats, {"g": "custom:GroupMessage:123", "g2": "custom:GroupMessage:123",
                                 "p": "custom:FriendMessage:456"})
        self.assertEqual(people, {"person": "456"})

    def test_explicit_memory_import_is_closed(self):
        with patch.object(m.sys, "argv", ["migrate.py", "memory", str(self.old), str(self.new)]):
            with self.assertRaises(SystemExit) as error:
                m.main()
        self.assertEqual(error.exception.code, 2)
        self.assertFalse((self.new / "memory.sqlite3").exists())

    def test_transcript_cutoff_names_self_reply_and_repeat(self):
        now = m.timestamp("2026-10-26 12:00:00")
        image = msgpack.packb([{"type": "reply", "data": "ref"}, {"type": "image", "data": ""}])   # 旧翎的话按原文取
        self.db.executemany("INSERT INTO mai_messages VALUES (?,?,?,?,?,?,?,?,?)", [
            ("old", "2026-09-26 11:59:59", "456", "昵称", None, "g", None, "过期", b""),
            ("edge", "2026-09-26 12:00:00", "480125293", "翎", "群名片", "g", "ref", "被引用的话 [图片]", image),
            ("edge", "2026-09-26 12:00:00", "480125293", "翎", "群名片", "g2", "ref", "重复", image),
            ("new", "2026-10-26 12:00:00", "456", "昵称", None, "p", None, "你好", b""),
            ("bad", "2026-10-26 12:00:00", "456", "昵称", None, "missing", None, "无会话", b"")])
        self.assertEqual(m.transcript(self.db, self.new, self.chats, "480125293", now)["迁入"], 2)
        self.assertEqual(m.transcript(self.db, self.new, self.chats, "480125293", now)["迁入"], 0)
        msgs = [json.loads(r[0]) for r in self.read_new("transcript.db", "SELECT data FROM msgs ORDER BY time")]
        self.assertTrue(msgs[0]["is_self"])
        self.assertTrue(all(msg["spoken_text"] == "" for msg in msgs))
        self.assertEqual((msgs[0]["name"], msgs[0]["text"], msgs[0]["reply_to"], msgs[0]["images"]),
                         ("群名片", "[图片]", "ref", []))
        self.assertEqual((msgs[1]["name"], msgs[1]["reply_to"], msgs[1]["is_self"]), ("昵称", None, False))

    def test_all_repeat_preserves_files_rules_and_readonly_sources(self):
        art = self.old / "plugins/xk205e3n.ling-gallery/approved-gallery/art"
        art.mkdir(parents=True)
        (art / "photo.png").write_bytes(b"photo")
        rules = {"next_id": 3, "rules": {"1": {"session_id": "g", "rule": "简短", "status": "removed"},
                                        "2": {"session_id": "missing", "rule": "跳过"}}}
        (self.old / "ling_group_style.json").write_text(json.dumps(rules), "utf-8")
        self.db.commit()
        sources = {p: hashlib.sha256(p.read_bytes()).digest() for p in self.old.rglob("*") if p.is_file()}
        output = io.StringIO()
        with patch.object(m.sys, "argv", ["migrate.py", "all", str(self.old), str(self.new)]), redirect_stdout(output):
            m.main()
            dest = self.new / "gallery/art/photo.png"
            self.assertEqual(dest.read_bytes(), b"photo")
            dest.write_bytes(b"keep")
            m.main()
        data = json.loads((self.new / "group_style.json").read_text("utf-8"))
        self.assertEqual(data, {"next_id": 3, "rules": {"1": {**rules["rules"]["1"], "chat": self.chats["g"]}}})
        self.assertEqual(dest.read_bytes(), b"keep")
        self.assertFalse((self.new / "memory.sqlite3").exists())
        self.assertIn("migrate_stickers.py", output.getvalue())
        self.assertIn("跳过未映射会话 missing", output.getvalue())
        self.assertTrue(all(hashlib.sha256(p.read_bytes()).digest() == digest for p, digest in sources.items()))
        with closing(m.readonly(self.old / "MaiBot.db")) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM chat_sessions")


if __name__ == "__main__":
    unittest.main()
