"""旧身份与旧私聊自动对齐：启动扫描、群聊实时匹配、重名防护、私聊合并与 /绑定 兜底（隔离子进程运行）。"""
import os
import subprocess
import sys
import unittest
from pathlib import Path


class IsolatedLegacyMatchTests(unittest.TestCase):
    def test_legacy_match_in_clean_subprocess(self):
        env = {**os.environ, "LING_LEGACY_MATCH_CHILD": "1", "PYTHONUTF8": "1"}
        result = subprocess.run([sys.executable, str(Path(__file__).resolve())],
                                cwd=Path(__file__).resolve().parents[1], env=env,
                                capture_output=True, text=True, encoding="utf-8", timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 4 tests", result.stderr)


if os.environ.get("LING_LEGACY_MATCH_CHILD"):
    import json
    import tempfile
    from unittest.mock import patch

    import numpy as np

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
    from ling_core import legacy_match, platform, runtime  # noqa: E402
    from ling_core.memory.store import MemoryStore, Note  # noqa: E402
    from ling_core.tools.draw_store import Store as DrawStore  # noqa: E402
    from ling_core.transcript import Msg, Transcript  # noqa: E402

    class LegacyMatchTests(unittest.TestCase):
        def setUp(self):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            self.root = Path(tmp.name)
            (self.root / "draw").mkdir(parents=True)
            self.group_no = "900000001"
            self.group_oid = "GRP_OID_724"
            self.group_chat = f"qqbot:GroupMessage:{self.group_oid}"
            (self.root / "official_map.json").write_text(json.dumps({
                "groups": {self.group_no: self.group_oid},
                "users": {"OWNER_OID": "100000001"},
                "bot_accounts": ["3999000111"],
            }, ensure_ascii=False, indent=1), "utf-8")

            self.transcript = Transcript(self.root / "transcript.db")
            self.addCleanup(self.transcript.db.close)
            self.memory = MemoryStore(self.root / "memory.sqlite3")
            self.addCleanup(self.memory.db.close)
            self.draws = DrawStore(self.root / "draw/draws.sqlite3")
            self.addCleanup(self.draws.close)

            platform._groups.clear()
            platform._users.clear()
            platform._bot_accounts.clear()
            platform.init(self.root)

            self.cfg = {
                "owner_qq": ["100000001"],
                "official": {"platform_id": "qqbot", "auto_match_legacy": True},
            }
            p = patch.multiple(
                runtime,
                create=True,
                data_dir=self.root,
                cfg=self.cfg,
                transcript=self.transcript,
            )
            p.start()
            self.addCleanup(p.stop)

            self._orig_mem_db = legacy_match._memory_db
            self._orig_draw_db = legacy_match._draw_db
            legacy_match._memory_db = lambda: self.memory.db
            legacy_match._draw_db = lambda: self.draws.db
            self.addCleanup(setattr, legacy_match, "_memory_db", self._orig_mem_db)
            self.addCleanup(setattr, legacy_match, "_draw_db", self._orig_draw_db)

        def test_scan_all_matches_existing_group_user_and_preserves_bot_accounts(self):
            self.transcript.add(Msg(self.group_chat, "old1", 100.0, "100000003", "Carol", "旧发言"))
            self.transcript.add(Msg(self.group_chat, "new1", 200.0, "OID_CAROL", "Carol", "新发言", nick="卡罗尔"))
            self.memory.add(Note(kind="person", subject="100000003", chat=self.group_chat, text="喜欢喝茶",
                                 time=100.0, evidence=[{"user_id": "100000003", "msg_id": "old1"}]),
                            np.array([1.0, 0.0], np.float32))
            self.memory.mark(f"profile:{self.group_chat}:100000003", "5")
            self.draws.insert(session=self.group_chat, user="100000003", name="Carol", event="old1",
                              request="old1", prompt="画猫", size="1024x1024", refs=[])
            (self.root / "group_style.json").write_text(json.dumps({
                "next_id": 2,
                "rules": {"1": {"id": "1", "chat": self.group_chat, "session_id": self.group_chat,
                                "requester_id": "100000003", "status": "active", "rule": "少用感叹号", "created_at": 1}},
            }, ensure_ascii=False, indent=1), "utf-8")

            legacy_match.scan_all()

            self.assertEqual(platform.qq_of("OID_CAROL"), "100000003")
            saved_map = json.loads((self.root / "official_map.json").read_text("utf-8"))
            self.assertEqual(saved_map["bot_accounts"], ["3999000111"])
            self.assertEqual(self.transcript.recent(self.group_chat)[0].user_id, "OID_CAROL")
            note = self.memory.db.execute("SELECT subject, evidence FROM notes").fetchone()
            self.assertEqual(note[0], "OID_CAROL")
            self.assertEqual(json.loads(note[1])[0]["user_id"], "OID_CAROL")
            self.assertEqual(self.memory.mark(f"profile:{self.group_chat}:OID_CAROL"), "5")
            self.assertEqual(self.memory.mark(f"profile:{self.group_chat}:100000003"), "")
            self.assertEqual(self.draws.db.execute("SELECT user FROM draws").fetchone()[0], "OID_CAROL")
            style = json.loads((self.root / "group_style.json").read_text("utf-8"))
            self.assertEqual(style["rules"]["1"]["requester_id"], "OID_CAROL")

        def test_realtime_group_match_skips_ambiguous_names_and_bot_name(self):
            self.transcript.add(Msg(self.group_chat, "o1", 10.0, "10001", "小明", "hi"))
            self.transcript.add(Msg(self.group_chat, "o2", 11.0, "10002", "小明", "yo"))
            self.transcript.add(Msg(self.group_chat, "o3", 12.0, "10003", "Grace", "好"))
            self.transcript.add(Msg(self.group_chat, "o4", 13.0, "10004", "翎", "测试"))
            legacy_match.scan_all()

            m_dup = Msg(self.group_chat, "n1", 20.0, "OID_DUP", "小明", "我在")
            self.transcript.add(m_dup)
            legacy_match.on_group_msg(m_dup)
            self.assertEqual(platform.qq_of("OID_DUP"), "")

            m_bot = Msg(self.group_chat, "n2", 21.0, "OID_BOT", "翎", "我在")
            self.transcript.add(m_bot)
            legacy_match.on_group_msg(m_bot)
            self.assertEqual(platform.qq_of("OID_BOT"), "")

            m_ok = Msg(self.group_chat, "n3", 22.0, "OID_MOON", "某新昵称", "我在", nick="Grace")
            self.transcript.add(m_ok)
            legacy_match.on_group_msg(m_ok)
            self.assertEqual(platform.qq_of("OID_MOON"), "10003")

        def test_private_realtime_match_and_bind_fallback(self):
            old_dave = "napcat:FriendMessage:100000002"
            old_b = "napcat:FriendMessage:100000004"
            self.transcript.add(Msg(old_dave, "p1", 50.0, "100000002", "Dave", "旧私聊"))
            self.transcript.add(Msg(old_dave, "p2", 51.0, "3999000111", "翎", "假旧号回复"))
            self.memory.add(Note(kind="person", subject="100000002", chat=old_dave, text="剧本作者", time=50.0),
                            np.array([0.0, 1.0], np.float32))
            self.transcript.add(Msg(old_b, "b1", 60.0, "100000004", "Alice", "旧私聊B"))
            legacy_match.scan_all()

            new_dave = Msg("qqbot:FriendMessage:OID_DAVE", "r1", 200.0, "OID_DAVE", "Dave", "你好")
            seen_at = legacy_match.on_private_msg(new_dave)
            self.assertEqual(seen_at, 51.0)
            self.assertEqual(platform.qq_of("OID_DAVE"), "100000002")
            rows = self.transcript.recent("qqbot:FriendMessage:OID_DAVE")
            self.assertEqual([r.user_id for r in rows], ["OID_DAVE", "self"])
            self.assertTrue(rows[1].is_self)
            self.assertEqual(self.memory.about("OID_DAVE", "person", 5, chat="qqbot:FriendMessage:OID_DAVE")[0].text, "剧本作者")

            self.assertTrue(legacy_match.bind_legacy_friend("OID_B", "100000004"))
            self.assertEqual(platform.qq_of("OID_B"), "100000004")
            self.assertFalse(platform.is_owner("OID_B", self.cfg))
            self.assertEqual(self.transcript.recent("qqbot:FriendMessage:OID_B")[0].text, "旧私聊B")

        def test_switch_off_stops_auto_matching(self):
            self.cfg["official"]["auto_match_legacy"] = False
            self.transcript.add(Msg(self.group_chat, "o1", 10.0, "10003", "Grace", "好"))
            self.transcript.add(Msg(self.group_chat, "n1", 20.0, "OID_MOON", "Grace", "新"))
            legacy_match.scan_all()
            legacy_match.on_group_msg(Msg(self.group_chat, "n2", 21.0, "OID_MOON", "Grace", "新2"))
            self.assertEqual(platform.qq_of("OID_MOON"), "")

    if __name__ == "__main__":
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(LegacyMatchTests)
        if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
            raise SystemExit(1)
elif __name__ == "__main__":
    unittest.main()
