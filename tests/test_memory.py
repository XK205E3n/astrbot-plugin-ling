"""记忆存储：去重、混合检索、作废。不连模型，向量用手写的。"""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

from ling_core.memory.store import MemoryStore, Note  # noqa: E402


def v(*xs):
    return np.array(xs, dtype=np.float32)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.s = MemoryStore(Path(self.tmp.name) / "m.sqlite3")
        self.addCleanup(self.s.db.close)

    def test_near_duplicate_only_updates_time(self):
        a = self.s.add(Note("person", "u1", "g", "Alice 在玩赛博朋克", 100), v(1, 0, 0))
        b = self.s.add(Note("person", "u1", "g", "Alice 最近在玩赛博朋克", 200), v(0.99, 0.05, 0))
        self.assertEqual(a, b)
        self.assertEqual(self.s.about("u1", "person", 5)[0].time, 200)
        c = self.s.add(Note("person", "u2", "g", "别人也在玩赛博朋克", 300), v(1, 0, 0))   # 不同的人不去重
        self.assertNotEqual(a, c)

    def test_search_merges_vector_and_text(self):
        self.s.add(Note("event", "", "g", "群里把 DeepSeek 叫大肥鱼", 1), v(1, 0, 0))
        self.s.add(Note("event", "", "g", "周末约了一起打使命召唤", 2), v(0, 1, 0))
        self.s.add(Note("self", "self", "", "去江边看了夜景", 3), v(0, 0, 1))
        hits = self.s.search(v(0, 0.9, 0.1), "大肥鱼", 2)
        self.assertEqual({n.text for n in hits}, {"群里把 DeepSeek 叫大肥鱼", "周末约了一起打使命召唤"})
        self.assertEqual([n.kind for n in self.s.search(v(0, 0, 1), "", 3, ("self",))], ["self"])

    def test_retire_hides_old_profile(self):
        old = self.s.add(Note("profile", "u1", "", "旧印象", 1), v(1, 0, 0))
        self.s.retire([old])
        self.s.add(Note("profile", "u1", "", "新印象", 2), v(0, 1, 0))
        self.assertEqual([n.text for n in self.s.about("u1", "profile", 5)], ["新印象"])
        self.assertEqual([n.text for n in self.s.search(v(1, 0, 0), "", 5)], [])  # 正交向量不算相关

    def test_backfill_vectors_for_native_notes(self):
        self.s.db.execute("INSERT INTO notes (kind, subject, chat, text, time, source) VALUES ('event','','g','迁移来的事',1,'chat:x')")
        rid = self.s.db.execute("SELECT max(id) FROM notes").fetchone()[0]
        self.s.db.execute("INSERT INTO notes_fts (rowid, text) VALUES (?, '迁移来的事')", (rid,))
        self.assertEqual([n.text for n in self.s.search(v(1, 0), "", 5)], [])          # 没向量时向量检索找不到
        self.s.set_vectors([rid], np.array([[2, 0]], dtype=np.float32))
        self.assertEqual([n.text for n in self.s.search(v(1, 0), "", 5)], ["迁移来的事"])

    def test_fictional_sources_stay_stored_but_leave_recall(self):
        rows = [
            ("self", "life", "江边散步", 1),
            ("self", "amx:ling_self_123", "江边夜景", 2),
            ("self", "amx:custom-episode-id", "江边拍照", 3),
            ("event", "amx:chat-summary", "江边话题", 4),
            ("person", "amx:person-fact", "江边喜好", 5),
            ("self", "chat:123", "江边讨论", 6),
        ]
        for kind, source, text, at in rows:
            cur = self.s.db.execute("INSERT INTO notes (kind,subject,chat,text,time,source,emb) VALUES (?,?,?,?,?,?,?)",
                                    (kind, "self", "g", text, at, source, v(1, 0).tobytes()))
            self.s.db.execute("INSERT INTO notes_fts (rowid,text) VALUES (?,?)", (cur.lastrowid, text))
        self.s.db.commit()
        before = self.s.db.execute("SELECT * FROM notes").fetchall()
        reopened = MemoryStore(Path(self.tmp.name) / "m.sqlite3")
        self.addCleanup(reopened.db.close)
        self.assertEqual(list(reopened.ids), [6])
        expected = {"江边讨论"}
        self.assertEqual({n.text for n in reopened.search(v(1, 0), "", 10)}, expected)
        self.assertEqual(reopened.search(None, "江边散步", 10), [])
        self.assertEqual([n.text for n in reopened.search(None, "江边讨论", 10)], ["江边讨论"])
        self.assertEqual([n.text for n in reopened.about("self", "self", 10)], ["江边讨论"])
        self.assertEqual(reopened.count("self", "self"), 1)
        self.assertEqual(reopened.db.execute("SELECT * FROM notes").fetchall(), before)

    def test_fts_filters_fiction_before_candidate_limit(self):
        for i in range(8):
            cur = self.s.db.execute("INSERT INTO notes (kind,subject,text,source) VALUES ('self','self','周末江边散步','life')")
            self.s.db.execute("INSERT INTO notes_fts (rowid,text) VALUES (?,'周末江边散步')", (cur.lastrowid,))
        valid = self.s.add(Note("event", "", "g", "周末江边散步的话题", 9, "chat:9"), v(1, 0))
        self.assertEqual([n.id for n in self.s.search(None, "江边散步", 1)], [valid])

    def test_backfill_skips_fictional_sources(self):
        from test_draw import stubs
        with patch.dict("sys.modules", stubs):
            from ling_core.memory.service import Memory
        for kind, source, text in (("self", "life", "日程"), ("self", "amx:custom-id", "旧经历"),
                                   ("event", "amx:chat", "聊天记忆"), ("self", "chat:123", "真实互动")):
            self.s.db.execute("INSERT INTO notes (kind,subject,text,source) VALUES (?,'self',?,?)", (kind, text, source))
        self.s.db.commit()
        memory = Memory(self.s)
        memory.embed = AsyncMock(return_value=np.array([[1, 0]], dtype=np.float32))
        asyncio.run(memory._backfill())
        memory.embed.assert_awaited_once_with(["真实互动"])
        self.assertEqual(self.s.db.execute("SELECT source, emb IS NULL, active FROM notes ORDER BY id").fetchall(),
                         [("life", 1, 1), ("amx:custom-id", 1, 1), ("amx:chat", 1, 1), ("chat:123", 0, 1)])

    def test_marks_and_count(self):
        self.assertEqual(self.s.mark("digest:g"), "")
        self.s.mark("digest:g", "123.5")
        self.assertEqual(self.s.mark("digest:g"), "123.5")
        self.s.add(Note("person", "u1", "g", "a", 10), v(1, 0))
        self.s.add(Note("person", "u1", "g", "b", 20), v(0, 1))
        self.assertEqual(self.s.count("u1", "person", 15), 1)


if __name__ == "__main__":
    unittest.main()
