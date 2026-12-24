"""记忆存储：一张 notes 表 + 全文索引（trigram，中文按字串匹配）+ 向量列。设计见 docs/memory-design.md。

kind：person（关于某个群友的事）、event（群里发生的事）、self（翎自己的经历）、profile（某人的长期印象）。
笔记最多几千条，检索直接在内存里用 numpy 算余弦，不需要向量库。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

DUP_SIMILARITY = 0.9      # 同一个人、同一类，向量这么像就当同一件事，只更新时间
# 旧库的群友、事件、画像和虚构生活都不能参与新翎的检索或画像整理。
RECALLABLE = "active=1 AND source!='life' AND source NOT GLOB 'amx:*'"


@dataclass
class Note:
    kind: str
    subject: str            # 群友 user_id；self；群里的事为空
    chat: str               # 来源聊天；旧迁移可能为空
    text: str
    time: float             # 来源消息或旧记录的时间，不保证等于事件发生时间。
    source: str = ""
    id: int = 0
    evidence: list[dict] = field(default_factory=list)


class MemoryStore:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, kind TEXT, subject TEXT, chat TEXT,
                text TEXT, time REAL, source TEXT, emb BLOB, active INTEGER DEFAULT 1);
            CREATE INDEX IF NOT EXISTS notes_subject ON notes(subject, kind);
            CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(text, content='notes', content_rowid='id', tokenize='trigram');
            CREATE TABLE IF NOT EXISTS marks (key TEXT PRIMARY KEY, value TEXT);
        """)
        if "evidence" not in {r[1] for r in self.db.execute("PRAGMA table_info(notes)")}:
            self.db.execute("ALTER TABLE notes ADD COLUMN evidence TEXT NOT NULL DEFAULT '[]'")
        self._load()

    def _load(self) -> None:
        rows = self.db.execute(f"SELECT id, emb FROM notes WHERE {RECALLABLE} AND emb IS NOT NULL").fetchall()
        self.ids = np.array([r[0] for r in rows], dtype=np.int64)
        self.vecs = np.stack([np.frombuffer(r[1], dtype=np.float32) for r in rows]) if rows else np.zeros((0, 1), np.float32)

    def add(self, note: Note, vec: np.ndarray) -> int:
        """写一条；和同一个人同一类的已有笔记几乎一样时只更新时间，返回已有的 id。"""
        vec = (vec / np.linalg.norm(vec)).astype(np.float32)
        same = self.db.execute(f"SELECT id FROM notes WHERE {RECALLABLE} AND kind=? AND subject=? AND chat=? "
                               "AND (evidence!='[]')=? AND (?=0 OR text=?)",
                               (note.kind, note.subject, note.chat, bool(note.evidence), bool(note.evidence), note.text)).fetchall()
        if note.kind != "profile" and same and len(self.ids):
            mask = np.isin(self.ids, [r[0] for r in same])
            if mask.any():
                sims = self.vecs[mask] @ vec
                if sims.max() >= DUP_SIMILARITY:
                    old = int(self.ids[mask][sims.argmax()])
                    self.db.execute("UPDATE notes SET time=max(time, ?), evidence=?, source=? WHERE id=?",
                                    (note.time, json.dumps(note.evidence, ensure_ascii=False), note.source, old))
                    self.db.commit()
                    return old
        cur = self.db.execute("INSERT INTO notes (kind, subject, chat, text, time, source, emb, evidence) VALUES (?,?,?,?,?,?,?,?)",
                              (note.kind, note.subject, note.chat, note.text, note.time, note.source, vec.tobytes(),
                               json.dumps(note.evidence, ensure_ascii=False)))
        self.db.execute("INSERT INTO notes_fts (rowid, text) VALUES (?, ?)", (cur.lastrowid, note.text))
        self.db.commit()
        self.ids = np.append(self.ids, cur.lastrowid)
        self.vecs = vec[None] if not len(self.vecs) or self.vecs.shape[1] != len(vec) else np.vstack([self.vecs, vec])
        return cur.lastrowid

    def set_vectors(self, ids: list[int], vecs: np.ndarray) -> None:
        """给迁移来的笔记补向量（不去重，迁移脚本已经去过重）。"""
        vecs = vecs / np.linalg.norm(vecs, axis=1, keepdims=True)
        self.db.executemany("UPDATE notes SET emb=? WHERE id=?",
                            [(v.astype(np.float32).tobytes(), i) for i, v in zip(ids, vecs)])
        self.db.commit()
        self._load()

    def retire(self, ids: list[int]) -> None:
        """作废（人物印象重写后旧的那条）。"""
        self.db.executemany("UPDATE notes SET active=0 WHERE id=?", [(i,) for i in ids])
        self.db.commit()
        self._load()

    @staticmethod
    def _notes(rows) -> list[Note]:
        return [Note(*r[:-1], evidence=json.loads(r[-1])) for r in rows]

    def about(self, subject: str, kind: str, limit: int, *, chat: str | None = None) -> list[Note]:
        rows = self.db.execute(f"SELECT kind, subject, chat, text, time, source, id, evidence FROM notes WHERE {RECALLABLE} "
                               "AND subject=? AND kind=? AND (? IS NULL OR chat=?) ORDER BY time DESC LIMIT ?",
                               (subject, kind, chat, chat, limit)).fetchall()
        return self._notes(rows)

    def search(self, vec: np.ndarray | None, text: str, limit: int, kinds: tuple[str, ...] = (), *,
               chat: str | None = None) -> list[Note]:
        """向量和全文各取一批，按名次合并（RRF）。"""
        scores: dict[int, float] = {}
        kind_sql = f" AND kind IN ({','.join('?' * len(kinds))})" if kinds else ""
        eligible = [r[0] for r in self.db.execute(f"SELECT id FROM notes WHERE {RECALLABLE} "
                    f"AND (? IS NULL OR chat=?){kind_sql}", [chat, chat, *kinds])]
        if vec is not None and len(self.ids):
            sims = self.vecs @ (vec / np.linalg.norm(vec)).astype(np.float32)
            candidates = np.where(np.isin(self.ids, eligible) & (sims >= 0.45))[0]
            for rank, i in enumerate(candidates[np.argsort(-sims[candidates])][: limit * 4]):
                scores[int(self.ids[i])] = scores.get(int(self.ids[i]), 0) + 1 / (60 + rank)
        if len(text) >= 3:
            quoted = '"' + text.replace('"', " ") + '"'
            rows = self.db.execute("SELECT rowid FROM notes_fts WHERE notes_fts MATCH ? "
                                   f"AND rowid IN (SELECT id FROM notes WHERE {RECALLABLE} "
                                   f"AND (? IS NULL OR chat=?){kind_sql}) ORDER BY rank LIMIT ?",
                                   [quoted, chat, chat, *kinds, limit * 4]).fetchall()
            for rank, (i,) in enumerate(rows):
                scores[i] = scores.get(i, 0) + 1 / (60 + rank)
        if not scores:
            return []
        marks = ",".join("?" * len(scores))
        rows = self.db.execute(f"SELECT kind, subject, chat, text, time, source, id, evidence FROM notes WHERE {RECALLABLE} "
                               f"AND id IN ({marks}){kind_sql}", [*scores, *kinds]).fetchall()
        return sorted(self._notes(rows), key=lambda n: -scores[n.id])[:limit]

    def mark(self, key: str, value: str | None = None) -> str:
        """存取小状态（某个聊天整理到哪了、人物印象上次重写时有几条）。"""
        if value is not None:
            self.db.execute("INSERT OR REPLACE INTO marks VALUES (?, ?)", (key, value))
            self.db.commit()
            return value
        row = self.db.execute("SELECT value FROM marks WHERE key=?", (key,)).fetchone()
        return row[0] if row else ""

    def count(self, subject: str, kind: str, since: float = 0, *, chat: str | None = None) -> int:
        return self.db.execute(f"SELECT count(*) FROM notes WHERE {RECALLABLE} AND subject=? AND kind=? AND time>? "
                               "AND (? IS NULL OR chat=?)", (subject, kind, since, chat, chat)).fetchone()[0]

