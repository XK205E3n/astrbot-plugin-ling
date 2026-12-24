"""管理员查运行情况（11-10）：只有管理员私聊能查，只读，密钥读不到。临时库，不联网。"""
import numpy  # noqa: F401  记忆模块要用；必须在 patch.dict(sys.modules) 之前导入，否则恢复时被移除、再也加载不了
import importlib
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from test_draw import runtime, stubs
from ling_core.transcript import Msg, Transcript

with patch.dict("sys.modules", stubs):
    aq = importlib.import_module("ling_core.tools.admin_query")

ADMIN = "napcat:FriendMessage:111"


class AdminQueryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = Path(tmp.name) / "data"
        self.root = data / "plugin_data/ling_core"
        (self.root / "draw").mkdir(parents=True)
        (data / "cmd_config.json").write_text(json.dumps({
            "provider": [{"id": "opencode/x", "model": "deepseek", "provider_source_id": "OpenCode Go", "custom_extra_body": {"reasoning_effort": "max"}}],
            "provider_sources": [{"id": "OpenCode Go", "api_base": "https://example.test", "timeout": 150, "key": ["sk-dummy-secret123456"]}]}), encoding="utf-8-sig")
        self.transcript = Transcript(self.root / "transcript.db")
        self.addCleanup(self.transcript.db.close)
        with closing(sqlite3.connect(self.root / "draw/draws.sqlite3")) as db, db:
            db.execute("create table draws (id, session, user, name, size, state, created)")
            now = time.time()
            db.executemany("insert into draws values (?,?,?,?,?,?,?)", [
                ("d1", "napcat:FriendMessage:100000002", "100000002", "Dave", "1536x1024", "ready", now - 60),
                ("d2", "napcat:FriendMessage:100000002", "100000002", "Dave", "1024x1024+gif", "ready", now - 30),
                ("d3", "napcat:GroupMessage:5", "100000001", "管理员", "1024x1024", "ready", now - 86400 * 3)])
        with closing(sqlite3.connect(self.root / "jobs.sqlite3")) as db, db:
            db.execute("create table jobs (id, chat, token, label, report)")
            db.execute("insert into jobs values ('j1', 'c', 'tok-secret', '算数', '用了 Bearer abcdefghijklmnop 访问 203.0.113.42 /home/alice/app')")
        self.cfg = {"owner_qq": ["111"], "draw": {"api_key": "draw-secret", "model": "gpt-image-2.6-flare"}}
        p = patch.multiple(runtime, create=True, cfg=self.cfg, data_dir=self.root, transcript=self.transcript,
                           request_messages=NS(get=lambda: self.requests))
        p.start()
        self.addCleanup(p.stop)
        self.tool = aq.AdminQueryTool()
        self.ask(ADMIN, "111")

    def ask(self, chat, user, mid="m-1"):
        self.transcript.add(Msg(chat=chat, msg_id=mid, time=time.time(), user_id=user, name="管理员", text="今天给 Dave 画了几张"))
        self.requests = frozenset({mid})

    async def query(self, chat=ADMIN, **kw):
        return await self.tool.call(chat, request_msg_id="m-1", **kw)

    async def test_only_the_admin_in_private_chat_this_turn(self):
        self.assertTrue(aq.is_admin_chat(ADMIN))
        self.assertFalse(aq.is_admin_chat("napcat:GroupMessage:111"))
        self.assertFalse(aq.is_admin_chat("napcat:FriendMessage:222"))
        self.ask("napcat:FriendMessage:222", "222")
        self.assertIn("没查", await self.query("napcat:FriendMessage:222", action="config"))
        self.ask("napcat:GroupMessage:9", "111")
        self.assertIn("没查", await self.query("napcat:GroupMessage:9", action="config"))
        self.requests = frozenset()
        self.assertIn("没查", await self.query(action="config"))

    async def test_counts_drawings_for_someone_today(self):
        sql = ("select name, count(*), sum(size like '%+gif') from draws.draws where user='100000002' "
               "and created >= today() group by name")
        result = json.loads(await self.query(action="sql", sql=sql))
        self.assertEqual(result["rows"], [["Dave", 2, 1]])
        result = json.loads(await self.query(action="sql", sql="select cst(created) from draws.draws order by created limit 1"))
        self.assertRegex(result["rows"][0][0], r"^\d\d-\d\d \d\d:\d\d:\d\d$")

    async def test_read_only_and_secrets_stay_hidden(self):
        for sql in ("delete from draws.draws", "insert into draws.draws(id) values ('x')", "update draws.draws set state='x'",
                    "attach database ':memory:' as x", "pragma draws.journal_mode=wal", "drop table draws.draws"):
            self.assertIn("查询没成", await self.query(action="sql", sql=sql), sql)
        self.assertIn("查询没成", await self.query(action="sql", sql="select 1; delete from draws.draws"))
        self.assertEqual(json.loads(await self.query(action="sql", sql="select count(*) from draws.draws"))["rows"], [[3]])
        row = json.loads(await self.query(action="sql", sql="select token, substr(token,1,3), label, report from jobs.jobs"))["rows"][0]
        self.assertEqual(row[:3], [None, None, "算数"])
        self.assertEqual(row[3], "用了 Bearer *** 访问 <server-ip> ~/app")
        tables = json.loads(await self.query(action="schema"))["tables"]
        self.assertNotIn("token", tables["jobs.jobs"]["columns"])
        self.assertIn("说明", tables["draws.draws"])
        config = await self.query(action="config")
        self.assertNotIn("secret", config)
        self.assertNotIn("example.test", config)
        self.assertIn("gpt-image-2.6-flare", config)
        self.assertIn('"timeout": 150', config)

    async def test_long_or_huge_queries_are_cut(self):
        with patch.object(aq, "SECONDS", 0.2):
            slow = "with recursive n(i) as (select 1 union all select i+1 from n) select count(*) from n"
            self.assertIn("查询没成", await self.query(action="sql", sql=slow))
        big = json.loads(await self.query(action="sql", sql="with recursive n(i) as (select 1 union all select i+1 from n where i<500) "
                                                            "select i, printf('%.300c', 'x') from n", limit=300))
        self.assertTrue(big["more_rows"])
        self.assertLessEqual(len(json.dumps(big, ensure_ascii=False)), aq.MAX_CHARS)


if __name__ == "__main__":
    unittest.main()
