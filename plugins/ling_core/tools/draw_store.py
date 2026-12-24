"""画图任务、送出标记与滚动用量。失败不占用量。"""
import json
import sqlite3
import time
import uuid


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS draws (
            id TEXT PRIMARY KEY, session TEXT, user TEXT, name TEXT, event TEXT, request TEXT,
            prompt TEXT, size TEXT, refs TEXT, state TEXT DEFAULT 'queued', error TEXT DEFAULT '',
            delivered INTEGER DEFAULT 0, created REAL, UNIQUE(session,event))""")
        # 重启后不自动再付一次画图费用。
        self.db.execute("UPDATE draws SET state='failed', error='中途停止' WHERE state IN ('queued','drawing')")

    def close(self):
        self.db.close()

    def get(self, draw_id):
        row = self.db.execute("SELECT * FROM draws WHERE id=?", (draw_id,)).fetchone()
        return dict(row) if row else None

    def find(self, session, event):
        row = self.db.execute("SELECT * FROM draws WHERE session=? AND event=?", (session, event)).fetchone()
        return dict(row) if row else None

    def pending_count(self, session):
        return self.db.execute("SELECT count(*) FROM draws WHERE session=? AND state IN ('queued','drawing')",
                               (session,)).fetchone()[0]

    def used_since(self, since, *, user="", session=""):
        sql, args = "SELECT count(*) FROM draws WHERE created>=? AND state IN ('queued','drawing','ready')", [since]
        for key, value in (("user", user), ("session", session)):
            if value:
                sql += f" AND {key}=?"
                args.append(value)
        return self.db.execute(sql, args).fetchone()[0]

    def insert(self, *, session, user, name, event, request, prompt, size, refs):
        draw_id = "draw_" + uuid.uuid4().hex[:12]
        self.db.execute("INSERT INTO draws(id,session,user,name,event,request,prompt,size,refs,created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (draw_id, session, user, name, event, request, prompt, size, json.dumps(refs), time.time()))
        return self.get(draw_id)

    def update(self, draw_id, **fields):
        self.db.execute("UPDATE draws SET " + ",".join(f"{k}=?" for k in fields) + " WHERE id=?", (*fields.values(), draw_id))

    def queued(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM draws WHERE state='queued' ORDER BY created")]

    def pending(self, session):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM draws WHERE session=? AND state IN ('queued','drawing') ORDER BY created", (session,))]

    def recent(self, session, since):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM draws WHERE session=? AND state='ready' AND created>=? ORDER BY created DESC LIMIT 10", (session, since))]

    def status(self, session, draw_id=""):
        sql = "SELECT id,state,created FROM draws WHERE session=?"
        args = [session]
        if draw_id:
            sql += " AND id=?"
            args.append(draw_id)
        return [dict(r) for r in self.db.execute(sql + " ORDER BY created DESC LIMIT 5", args)]

    def expire(self, before):
        ids = [r[0] for r in self.db.execute("SELECT id FROM draws WHERE created<? AND state!='expired'", (before,))]
        self.db.execute("UPDATE draws SET state='expired' WHERE created<? AND state!='expired'", (before,))
        return ids
