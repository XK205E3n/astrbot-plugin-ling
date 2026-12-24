"""来源保留、聊天边界和失败时的恢复行为；不调用模型。"""
import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from test_draw import stubs
with patch.dict("sys.modules", stubs):
    from ling_core.memory.service import Memory
runtime = Memory.recall.__globals__["runtime"]
from ling_core.memory.store import MemoryStore, Note
from ling_core.transcript import Msg, Transcript


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = MemoryStore(Path(self.tmp.name) / "m.db")
        self.addCleanup(self.store.db.close)
        self.memory = Memory(self.store)
        self.vector = np.array([1, 0], dtype=np.float32)

    def msg(self, **kwargs):
        return Msg(**dict(dict(chat="g", msg_id="1", time=123456, user_id="u", name="甲",
                              text="我喜欢赛博朋克"), **kwargs))

    def item(self, **kwargs):
        return dict(dict(kind="person", subject="u", text="甲喜欢赛博朋克",
                         evidence=[{"msg_id": "1", "quote": "喜欢赛博朋克"}]), **kwargs)

    def test_pause_skips_digest_and_vectors_without_starving_other_chats(self):
        from ling_core import platform
        platform._groups.update({"paused": "G_PAUSED", "open": "G_OPEN"})
        self.addCleanup(platform._groups.pop, "paused", None)
        self.addCleanup(platform._groups.pop, "open", None)
        self.log = Transcript(Path(self.tmp.name) / "test-transcript.db")
        self.addCleanup(self.log.db.close)
        chat = "qqbot:GroupMessage:G_PAUSED"
        other = "qqbot:GroupMessage:G_OPEN"
        for group in (chat, other):
            self.log.add(self.msg(chat=group, msg_id=group))
            self.store.db.execute("INSERT INTO notes(kind,subject,chat,text,source) VALUES ('event','',?,?,?)",
                                  (group, group, "chat:test"))
        self.store.db.commit()
        cfg = {"shadow": True, "official": {"platform_id": "qqbot"}, "shadow_groups": ["paused"],
               "shadow_group_settings": [{"group": "paused", "enabled": False}],
               "memory": {"write_enabled": True, "embedding_provider_id": "test"}}
        with patch.object(runtime, "cfg", cfg), patch.object(runtime, "transcript", self.log, create=True), \
                patch.object(self.memory, "_digest", AsyncMock()) as digest, \
                patch.object(self.memory, "embed", AsyncMock(return_value=np.array([self.vector]))) as embed:
            asyncio.run(self.memory.tick())
            digest.assert_awaited_once_with(other)
            embed.assert_awaited_once_with([other])

    def test_resumed_digest_never_extracts_paused_messages(self):
        self.log = Transcript(Path(self.tmp.name) / "test-transcript.db")
        self.addCleanup(self.log.db.close)
        for i in range(5):
            self.log.add(self.msg(msg_id=str(i), chat="g", skip_memory=True, text="暂停期间的话"))
        with patch.object(runtime, "transcript", self.log, create=True), \
                patch.object(self.memory, "ask", AsyncMock(return_value="[]")) as ask:
            asyncio.run(self.memory._digest("g"))
            ask.assert_not_awaited()
            for i in range(5, 10):
                self.log.add(self.msg(msg_id=str(i), chat="g", text="恢复后的话"))
            asyncio.run(self.memory._digest("g"))
            ask.assert_awaited_once()
            self.assertNotIn("暂停期间的话", ask.await_args.args[0])
            self.assertIn("恢复后的话", ask.await_args.args[0])

    def test_source_validation_and_persistence(self):
        msg = self.msg()
        note = self.memory.validated(self.item(), {"1": msg}, "g")
        self.store.add(note, self.vector)
        saved = self.store.about("u", "person", 1, chat="g")[0]
        self.assertEqual(saved.time, msg.time)
        self.assertEqual(saved.evidence, [{"msg_id": "1", "user_id": "u", "time": msg.time, "quote": "喜欢赛博朋克"}])
        self.assertIn("作者u", self.memory.format([saved]))
        self.assertIn("记于1970-01-02", self.memory.format([saved]))

    def test_invented_source_quote_or_wrong_speaker_rejected(self):
        msg = self.msg(quote_text="我在玩原神", quote_name="乙")
        for item in (self.item(subject="other"), self.item(evidence=[{"msg_id": "missing", "quote": "喜欢"}]),
                     self.item(evidence=[{"msg_id": "1", "quote": "我在玩原神"}])):
            self.assertIsNone(self.memory.validated(item, {"1": msg}, "g"))
        for msg in (self.msg(is_self=True), self.msg(shadow=True), self.msg(text="[图：喜欢赛博朋克]"),
                    self.msg(forward_text="甲：我喜欢赛博朋克")):
            self.assertIsNone(self.memory.validated(self.item(), {"1": msg}, "g"))

    def test_fourth_source_installation_is_displayed_without_inventing_missing_evidence(self):
        texts = ["我记得有个插件", "它会提示改用别的词", "我还看过说明", "当时我还装了"]
        sources = {str(i): self.msg(msg_id=str(i), spoken_text=text, time=123456 + i)
                   for i, text in enumerate(texts, 1)}
        refs = [{"msg_id": mid, "quote": m.spoken_text} for mid, m in sources.items()]
        note = self.memory.validated(self.item(text="甲装过这个插件", evidence=refs), sources, "g")
        rendered = self.memory.format([note])
        self.assertIn("来源4条", rendered)
        for mid, message in sources.items():
            self.assertIn(f"#{mid} 作者u", rendered)
            self.assertIn(message.spoken_text, rendered)
        # 第四条不存在或来自他人时，不能沿用该条安装证据。
        self.assertIsNone(self.memory.validated(self.item(evidence=refs), dict(list(sources.items())[:3]), "g"))
        sources["4"].user_id = "other"
        self.assertIsNone(self.memory.validated(self.item(evidence=refs), sources, "g"))
        note = self.memory.validated(self.item(text="甲提到这个插件", evidence=refs[:3]), sources, "g")
        self.assertIn("来源3条", self.memory.format([note]))
        self.assertNotIn("当时我还装了", self.memory.format([note]))

    def test_evidence_keeps_negation_and_plan_as_quotes(self):
        for text in ("我没装过这个插件", "我打算装这个插件"):
            message = self.msg(spoken_text=text)
            note = self.memory.validated(self.item(text="甲的插件自述", evidence=[{"msg_id": "1", "quote": text}]),
                                         {"1": message}, "g")
            self.assertIn(f"「{text}」", self.memory.format([note]))

    def test_spoken_field_keeps_only_user_text(self):
        msg = self.msg(text="我喜欢赛博朋克 [图：原神]", quote_text="我在玩原神")
        msg.spoken_text = "我喜欢赛博朋克"
        self.assertIsNotNone(self.memory.validated(self.item(), {"1": msg}, "g"))
        self.assertIsNone(self.memory.validated(self.item(evidence=[{"msg_id": "1", "quote": "原神"}]), {"1": msg}, "g"))

    def test_chat_scope_applies_before_ranking_and_dedup(self):
        for chat in ("elsewhere", "g", ""):
            self.store.add(Note("person", "u", chat, "喜欢赛博朋克", 1), self.vector)
        self.assertEqual(self.store.count("u", "person", chat="g"), 1)
        self.assertEqual([n.chat for n in self.store.about("u", "person", 5, chat="g")], ["g"])
        self.assertEqual([n.chat for n in self.store.search(self.vector, "赛博朋克", 1, chat="g")], ["g"])
        self.assertEqual([n.chat for n in self.store.search(None, "赛博朋克", 1, chat="g")], ["g"])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM notes").fetchone()[0], 3)

    def test_existing_database_migrates_without_claiming_evidence(self):
        path = Path(self.tmp.name) / "legacy.db"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY,kind TEXT,subject TEXT,chat TEXT,text TEXT,time REAL,source TEXT,emb BLOB,active INTEGER DEFAULT 1)")
            db.execute("INSERT INTO notes(kind,subject,chat,text,time,source) VALUES('person','u','','旧事实',1,'amx:fact')")
        db.close()
        old = MemoryStore(path)
        self.addCleanup(old.db.close)
        notes = old.about("u", "person", 5)
        self.assertEqual(notes, [])
        self.assertEqual(old.search(None, "旧事实", 5), [])
        self.assertEqual(old.about("u", "person", 5, chat="g"), [])

    def test_local_lookup_and_embedding_timeout_stay_in_chat(self):
        for chat in ("private", "g"):
            self.store.add(Note("person", "u", chat, "喜欢赛博朋克", 1), self.vector)
        self.memory.embed = AsyncMock(side_effect=TimeoutError("slow"))
        with patch.object(self.memory, "ready", return_value=False):
            self.assertEqual([n.chat for n in asyncio.run(self.memory.lookup("赛博朋克", "g"))], ["g"])
        self.memory.embed.assert_not_awaited()
        with patch.object(self.memory, "ready", return_value=True):
            self.assertEqual([n.chat for n in asyncio.run(self.memory.lookup("赛博朋克", "g"))], ["g"])

    def test_unread_current_id_survives_three_hour_context_window(self):
        transcript = Transcript(Path(self.tmp.name) / "unread.db")
        self.addCleanup(transcript.db.close)
        transcript.add(self.msg(msg_id="unread", time=1))
        transcript.add(self.msg(msg_id="other", time=2, text="其他旧话题"))
        self.memory.lookup = AsyncMock(return_value=[])
        with patch.object(runtime, "transcript", transcript, create=True), \
                patch.object(runtime, "request_messages", ContextVar("test_unread", default=frozenset({"unread"})), create=True):
            asyncio.run(self.memory.recall("g"))
        self.memory.lookup.assert_awaited_once_with("我喜欢赛博朋克", "g")

    def test_low_information_does_not_embed_or_use_old_window(self):
        transcript = Transcript(Path(self.tmp.name) / "t.db")
        self.addCleanup(transcript.db.close)
        import time
        transcript.add(self.msg(msg_id="old", time=time.time(), text="聊聊喜欢赛博朋克的事情"))
        self.memory.embed = AsyncMock()
        with patch.object(runtime, "transcript", transcript, create=True), \
                patch.object(runtime, "request_messages", ContextVar("test_memory_new", default=frozenset()), create=True):
            for text in ("😂😂", "哈哈哈哈", "不是这张图", "嗯", "更正一下"):
                transcript.add(self.msg(text=text, time=time.time()))
                token = runtime.request_messages.set(frozenset({"1"}))
                try:
                    self.assertEqual(asyncio.run(self.memory.recall("g")), "")
                finally:
                    runtime.request_messages.reset(token)
        self.memory.embed.assert_not_awaited()

    def test_failed_profile_embedding_preserves_old(self):
        old = self.store.add(Note("profile", "u", "g", "旧印象", 1, "profile"), self.vector)
        for i in range(8):
            # 正交交替会去重，直接插入独立事实用于达到重写门槛。
            self.store.db.execute("INSERT INTO notes(kind,subject,chat,text,time,source) VALUES('person','u','g',?,?,'chat:fact')", (str(i), i + 2))
        self.memory.ask = AsyncMock(return_value="新印象")
        self.memory.embed = AsyncMock(side_effect=TimeoutError("embedding failed"))
        with self.assertRaises(TimeoutError):
            asyncio.run(self.memory._maybe_profile("u", "甲", "g"))
        prompt = self.memory.ask.await_args.args[0]
        self.assertIn(f"笔记#{old}", prompt)
        self.assertIn("汇总未逐句核对", prompt)
        self.assertEqual([n.id for n in self.store.about("u", "profile", 1, chat="g")], [old])
        self.assertEqual(self.store.mark("profile:g:u"), "")

    def test_similar_profile_replacement_saves_new_body(self):
        old = self.store.add(Note("profile", "u", "g", "旧印象", 1, "profile"), self.vector)
        for i in range(8):
            self.store.db.execute("INSERT INTO notes(kind,subject,chat,text,time,source) VALUES('person','u','g',?,?,'chat:fact')", (str(i), i + 2))
        self.memory.ask = AsyncMock(return_value="有变化的新印象")
        self.memory.embed = AsyncMock(return_value=self.vector[None])
        asyncio.run(self.memory._maybe_profile("u", "甲", "g"))
        current = self.store.about("u", "profile", 5, chat="g")
        self.assertEqual([n.text for n in current], ["有变化的新印象"])
        self.assertNotEqual(current[0].id, old)
        self.assertEqual(self.store.db.execute("SELECT active FROM notes WHERE id=?", (old,)).fetchone()[0], 0)
        self.assertGreater(float(self.store.mark("profile:g:u")), 0)

    def test_bad_batch_is_recoverable_and_not_marked_done(self):
        import time
        transcript = Transcript(Path(self.tmp.name) / "batch.db")
        self.addCleanup(transcript.db.close)
        for i in range(5):
            transcript.add(self.msg(msg_id=str(i), time=time.time() - 3600 + i))
        self.memory.ask = AsyncMock(return_value="broken json")
        with patch.object(runtime, "transcript", transcript, create=True):
            asyncio.run(self.memory._digest("g"))
        record = json.loads(self.store.mark("digest-rejected:g:0:4"))
        self.assertEqual(len(record["input"]), 5)
        self.assertEqual(record["output"], "broken json")
        self.assertEqual(record["input"][0]["name"], "甲")
        self.assertIsNotNone(datetime.fromisoformat(record["input"][0]["time"]).utcoffset())
        self.assertEqual(self.store.mark("digest:g"), "")
        self.assertEqual(len(transcript.recent("g")), 5)

    def test_bounded_batch_leaves_unseen_sources_for_next_tick(self):
        import time
        transcript = Transcript(Path(self.tmp.name) / "bounded.db")
        self.addCleanup(transcript.db.close)
        at = time.time()
        for i in range(45):
            transcript.add(self.msg(msg_id=f"{i:02}", time=at))
        item = self.item(evidence=[{"msg_id": "41", "quote": "喜欢赛博朋克"}])
        self.memory.ask = AsyncMock(return_value=json.dumps([item], ensure_ascii=False))
        self.memory.embed = AsyncMock(return_value=self.vector[None])
        with patch.object(runtime, "transcript", transcript, create=True):
            asyncio.run(self.memory._digest("g"))
            self.assertEqual(self.store.about("u", "person", 5, chat="g"), [])
            self.memory.embed.assert_not_awaited()
            asyncio.run(self.memory._digest("g"))
        batches = [json.loads(call.args[0].rsplit("聊天记录：\n", 1)[1]) for call in self.memory.ask.await_args_list]
        self.assertEqual([len(batch) for batch in batches], [40, 5])
        self.assertEqual({m["msg_id"] for m in batches[0]} & {m["msg_id"] for m in batches[1]}, set())
        self.assertEqual(self.store.about("u", "person", 5, chat="g")[0].evidence[0]["msg_id"], "41")
        self.assertEqual(json.loads(self.store.mark("digest-cursor:g")), [at, "44"])

    def test_character_budget_keeps_first_oversize_message_whole(self):
        import time
        transcript = Transcript(Path(self.tmp.name) / "oversize.db")
        self.addCleanup(transcript.db.close)
        for i in range(5):
            transcript.add(self.msg(msg_id=str(i), time=time.time() - 3600 + i, text="完整正文" * 2500))
        self.memory.ask = AsyncMock(return_value="[]")
        with patch.object(runtime, "transcript", transcript, create=True):
            asyncio.run(self.memory._digest("g"))
        sent = json.loads(self.memory.ask.await_args.args[0].rsplit("聊天记录：\n", 1)[1])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["text"], "完整正文" * 2500)
        self.assertEqual(json.loads(self.store.mark("digest-cursor:g"))[1], "0")
