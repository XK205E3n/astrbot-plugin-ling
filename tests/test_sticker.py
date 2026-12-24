"""表情包离线测试：临时 SQLite、假识图与假嵌入响应，不起宿主、不联网。"""
import asyncio
import hashlib
import importlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from PIL import Image
from test_draw import png, runtime, stubs

with patch.dict("sys.modules", stubs):
    s = importlib.import_module("ling_core.tools.sticker")
from ops.migrate_stickers import migrate

CHAT = "napcat:GroupMessage:123"
QQ_CHAT = "qqbot:GroupMessage:GROUP123"


def _gif_bytes(size=(240, 240), frames=18, colors=True):
    out = io.BytesIO()
    imgs = []
    for i in range(frames):
        im = Image.new("RGBA", size, ((i * 37) % 255, (i * 83) % 255, (i * 19) % 255, 255))
        imgs.append(im)
    imgs[0].save(out, format="GIF", save_all=True, append_images=imgs[1:], duration=80, loop=0)
    return out.getvalue()


class StickerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        cfg = {"collect": True, "max_count": 3, "blocked_hashes": [], "cooldown_seconds": 600,
               "min_gap_seconds": 90, "base_rate": 0.24, "meme_boost": 0.50, "max_rate": 0.78, "max_upload_mb": 2.0}
        self.vision = AsyncMock(return_value=NS(role="assistant", completion_text='{"ok":true,"description":"无语,无奈"}'))
        p = patch.multiple(runtime, create=True, data_dir=self.root,
                           cfg={"sticker": cfg, "vision_provider_ids": ["vision"], "memory": {}},
                           context=NS(llm_generate=self.vision, get_provider_by_id=lambda _: None),
                           request_messages=ContextVar("st_req", default=frozenset()),
                           transcript=NS(recent=lambda _: []))
        p.start()
        self.addCleanup(p.stop)
        self.tool = s.StickerTool()
        self.tool.start()
        self.addCleanup(self.tool.close)

    def add(self, key, description="无语,无奈", own=0, banned=0, last=0):
        path = self.root / f"{key}.png"
        path.write_bytes(png() + key.encode())
        hash = hashlib.sha256(path.read_bytes()).hexdigest()
        self.tool.add(path, hash, description)
        with self.tool.db:
            self.tool.db.execute("UPDATE stickers SET own=?,banned=?,last_used=? WHERE hash=?", (own, banned, last, hash))
        return hash, path

    async def test_keywords_own_preference_rotation_and_no_match(self):
        other, _ = self.add("other")
        own, _ = self.add("own", own=1)
        res = await self.tool.call(CHAT, "无语")
        self.assertIn(own, res)
        self.assertIn(other, res)
        self.assertEqual(
            s._score_candidate("无语", "无语,无奈", own=1),
            s._score_candidate("无语", "无语,无奈", own=0),
        )
        self.assertLessEqual(
            s._score_candidate("无语,沉默", "无语,沉默") - s._score_candidate("无语,沉默", "无语,看戏"),
            0.15,
        )
        self.assertLess(
            s._score_candidate("无语", "无语", used=8),
            s._score_candidate("无语", "无语", used=0),
        )
        with self.tool.db:
            self.tool.db.execute("UPDATE stickers SET last_used=? WHERE hash=?", (1_800_000_000.0, own))
        with patch.object(s.time, "time", return_value=1_800_000_100.0):
            self.assertLess(
                s._score_candidate("无语", "无语,无奈", used_at=1_800_000_000.0, now=1_800_000_100.0),
                s._score_candidate("无语", "无语,无奈", used_at=0.0, now=1_800_000_100.0),
            )
        self.assertIn("用文字", await self.tool.call(CHAT, "好耶"))
        self.assertEqual(s.match_score("我很无语", "无语,无奈"), 1)
        self.assertEqual(s.match_score("困", "困惑"), 0)
        self.assertEqual(s.match_score("笑死", "笑死,嘲讽"), 0)
        self.assertEqual(s.match_score("嘲讽", "笑死,嘲讽"), 1)

    async def test_wide_rotation_and_shuffled_candidates(self):
        runtime.cfg["sticker"]["max_count"] = 10
        heavy, _ = self.add("heavy", "无语,沉默,麻了", own=1)
        with self.tool.db:
            self.tool.db.execute("UPDATE stickers SET used=15 WHERE hash=?", (heavy,))
        others = [self.add(f"alt{i}", "无语,看戏")[0] for i in range(7)]
        first_slots = set()
        seen_all = set()
        for _ in range(15):
            res = await self.tool.call(CHAT, "无语,沉默,看戏")
            lines = [line for line in res.splitlines() if line.startswith("[图 sticker:")]
            self.assertEqual(len(lines), 5)
            first_slots.add(lines[0])
            seen_all.update(lines)
        self.assertGreater(len(first_slots), 1)
        self.assertTrue(any(f"[图 sticker:{h}]" in first_slots for h in others))
        self.assertGreater(len(seen_all), 5)

    async def test_harsh_distinguishes_strong_vs_mild_with_neutral_tags(self):
        mild, _ = self.add("mild", "无语,嫌弃,尴尬,无奈")
        strong, _ = self.add("strong", "无语,嘲讽,挑衅")
        mild_only, _ = self.add("mild_only", "嫌弃,不屑")
        res = await self.tool.call(CHAT, "无语")
        self.assertIn(mild, res)
        self.assertNotIn(strong, res)
        self.assertNotIn(mild_only, res)
        self.assertIn(strong, await self.tool.call(CHAT, "嘲讽"))

    async def test_semantic_embedding_recall_and_keyword_fallback(self):
        cry, _ = self.add("cry", "委屈,流泪,破防,悲伤")
        happy, _ = self.add("happy", "开心,得意,笑死")
        vectors = {
            "委屈,流泪,破防,悲伤": [1.0, 0.0, 0.0],
            "开心,得意,笑死": [0.0, 1.0, 0.0],
            "一起哭穷": [0.95, 0.05, 0.0],
        }
        provider = NS(get_embeddings=AsyncMock(side_effect=lambda texts: [vectors.get(t, [0.0, 0.0, 1.0]) for t in texts]))
        runtime.cfg["memory"] = {"embedding_provider_id": "emb"}
        runtime.context = NS(llm_generate=self.vision, get_provider_by_id=lambda _: provider)
        res = await self.tool.call(CHAT, "一起哭穷")
        self.assertIn(cry, res)
        self.assertNotIn(happy, res)
        # 嵌入服务报错时优雅退回词面匹配
        provider.get_embeddings = AsyncMock(side_effect=RuntimeError("down"))
        self.assertIn(happy, await self.tool.call(CHAT, "开心"))

    async def test_archive_stickers_merged_deduped_and_cooled(self):
        archive_root = self.root / "archive"
        common_dir = archive_root / "common" / "表情包"
        chat_dir = archive_root / "chats" / s.hashlib.sha256(QQ_CHAT.encode()).hexdigest()[:16] / "表情包"
        common_dir.mkdir(parents=True)
        chat_dir.mkdir(parents=True)
        (common_dir / "蓝发女仆_按红按钮.gif").write_bytes(_gif_bytes(size=(32, 32), frames=2))
        (chat_dir / "蓝发女仆_按红按钮.gif").write_bytes(_gif_bytes(size=(32, 32), frames=2))
        (chat_dir / "仅本群_偷看.png").write_bytes(png())
        with sqlite3.connect(self.root / "archive.sqlite3") as adb:
            adb.execute("CREATE TABLE items (id TEXT PRIMARY KEY, area TEXT, chat TEXT, path TEXT, size INTEGER, "
                        "sha256 TEXT, kind TEXT, source TEXT, requester TEXT, note TEXT, saved REAL, review TEXT)")
            adb.executemany(
                "INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    ("common1", "common", "", "表情包/蓝发女仆_按红按钮.gif", 100, "h1", "image", "", "", "按红按钮动图", 100.0, "ok"),
                    ("chatdup", "chat", QQ_CHAT, "表情包/蓝发女仆_按红按钮.gif", 100, "h1", "image", "", "", "副本", 90.0, "ok"),
                    ("chatonly", "chat", QQ_CHAT, "表情包/仅本群_偷看.png", 100, "h2", "image", "", "", "本群专属", 80.0, "ok"),
                ],
            )
        adb.close()
        with patch.object(s, "ARCHIVE_ROOT", archive_root):
            res = await self.tool.call(QQ_CHAT, "按红按钮")
            self.assertIn("[图 keep:common1]", res)
            self.assertNotIn("chatdup", res)
            self.assertNotIn("keep:common1", await self.tool.call("qqbot:GroupMessage:OTHER", "偷看"))
            self.assertIn("[图 keep:chatonly]", await self.tool.call(QQ_CHAT, "偷看"))
            self.tool.record_archive_send(QQ_CHAT, "common1")
            self.assertIn("用文字", await self.tool.call(QQ_CHAT, "按红按钮"))

    async def test_dynamic_rate_and_mood_context(self):
        self.assertLess(s.dynamic_rate(0, 10, False), s.dynamic_rate(1, 10, False))
        self.assertLess(s.dynamic_rate(1, 10, False), s.dynamic_rate(1, 10, True))
        self.assertLessEqual(s.dynamic_rate(10, 10, True), 0.78)
        self.assertTrue(s.StickerTool._is_meme_msg(NS(
            is_self=False, withdrawn=False, meme_image=False,
            forward_text="", forward_images=(), images=(), text="[表情:捂脸]", spoken_text="[表情:捂脸]")))
        self.assertTrue(s.StickerTool._is_meme_msg(NS(
            is_self=False, withdrawn=False, meme_image=False,
            forward_text="", forward_images=(), images=["a.png"], text="[表情:] [图片:a]", spoken_text="[表情:]")))
        self.assertFalse(s.StickerTool._is_meme_msg(NS(
            is_self=False, withdrawn=False, meme_image=False,
            forward_text="", forward_images=(), images=["a.png"], text="[表情:] 哈哈哈这什么东西", spoken_text="[表情:] 哈哈哈这什么东西")))
        self.assertFalse(s.StickerTool._is_meme_msg(NS(
            is_self=False, withdrawn=False, meme_image=True,
            forward_text="", forward_images=(), images=["a.png"], text="[图片：这是一张推特截图，吐槽今天上班]", spoken_text="")))

        now = 1_800_000_000.0
        plain_msgs = [NS(msg_id=f"p{i}", time=now - 10 + i, is_self=False, withdrawn=False,
                         meme_image=False, images=[], text="纯文字聊天", spoken_text="纯文字聊天",
                         forward_text="", forward_images=()) for i in range(4)]
        runtime.transcript = NS(recent=lambda _: plain_msgs)
        runtime.request_messages.set(frozenset({"p3"}))
        low_yes = self.tool.mood_context(QQ_CHAT, now=now, rng=NS(random=lambda: 0.05))
        low_no = self.tool.mood_context(QQ_CHAT, now=now, rng=NS(random=lambda: 0.25))
        self.assertIn("文字聊天", low_no)
        self.assertIn("ling_sticker", low_no)
        self.assertIn("贴题的表情包", low_yes)
        self.assertIn("不要无缘无故单发", low_yes)

        meme_msgs = [*plain_msgs, NS(msg_id="m1", time=now - 2, is_self=False, withdrawn=False,
                                      meme_image=True, images=["a.png"], text="[图片：笑死]", spoken_text="",
                                      forward_text="", forward_images=())]
        runtime.transcript = NS(recent=lambda _: meme_msgs)
        runtime.request_messages.set(frozenset({"m1"}))
        high = self.tool.mood_context(QQ_CHAT, now=now, rng=NS(random=lambda: 0.45))
        self.assertIn("ling_sticker", high)
        self.assertIn("默认配一句简短贴题的话", high)

        self.tool.record_archive_send(QQ_CHAT, "k1", now=now)
        cooldown_hint = self.tool.mood_context(QQ_CHAT, now=now + 10, rng=NS(random=lambda: 0.0))
        self.assertIn("不要连发表情包", cooldown_hint)

    async def test_large_image_compression_and_rollback(self):
        big = self.root / "big.png"
        # 生成高分辨率噪点 PNG（超过 50KB 测试上限）
        import numpy as np
        arr = np.random.default_rng(7).integers(0, 255, (800, 800, 3), dtype=np.uint8)
        Image.fromarray(arr, "RGB").save(big, "PNG")
        hash_val = hashlib.sha256(big.read_bytes()).hexdigest()
        self.tool.add(big, hash_val, "无语,测试")
        runtime.cfg["sticker"]["max_upload_mb"] = 0.05
        with patch.object(s.time, "time", return_value=2_000_000_000.0):
            part, _ = await self.tool.resolve(CHAT, hash_val)
            self.assertLessEqual(Path(part).stat().st_size, 50 * 1024)
            self.assertEqual(self.tool.db.execute("SELECT used FROM stickers WHERE hash=?", (hash_val,)).fetchone()[0], 1)
            self.tool.rollback_send(CHAT, hash_val)
            self.assertEqual(self.tool.db.execute("SELECT used FROM stickers WHERE hash=?", (hash_val,)).fetchone()[0], 0)
            self.assertIsNone(self.tool.db.execute("SELECT 1 FROM sends WHERE chat=? AND hash=?", (CHAT, hash_val)).fetchone())

    def test_official_collect_candidate_filters_screenshots_and_text(self):
        small_meme = self.root / "meme.png"
        small_meme.write_bytes(png((128, 128)))
        hd_meme = self.root / "hd.png"
        hd_meme.write_bytes(png((2048, 2048)))
        tiny_dot = self.root / "tiny.png"
        tiny_dot.write_bytes(png((20, 20)))
        huge_shot = self.root / "huge.png"
        huge_shot.write_bytes(png((2200, 2200)))
        tall_shot = self.root / "tall.png"
        tall_shot.write_bytes(png((400, 1600)))
        untagged_meme = NS(chat=QQ_CHAT, spoken_text="", images=[str(small_meme)], meme_image=True)
        face_tag_msg = NS(chat=QQ_CHAT, spoken_text="[表情:]", images=[str(small_meme)], meme_image=False)
        hd_face_msg = NS(chat=QQ_CHAT, spoken_text="[表情:]", images=[str(hd_meme)], meme_image=True)
        self.assertIsNone(s.official_collect_candidate(untagged_meme))
        self.assertEqual(s.official_collect_candidate(face_tag_msg), str(small_meme))
        self.assertEqual(s.official_collect_candidate(hd_face_msg), str(hd_meme))
        self.assertIsNone(s.official_collect_candidate(NS(chat=QQ_CHAT, spoken_text="[表情:]", images=[str(tiny_dot)], meme_image=True)))
        self.assertIsNone(s.official_collect_candidate(NS(chat=QQ_CHAT, spoken_text="[表情:]", images=[str(huge_shot)], meme_image=True)))
        self.assertIsNone(s.official_collect_candidate(NS(chat=QQ_CHAT, spoken_text="[表情:] 哈哈哈", images=[str(small_meme)], meme_image=True)))
        self.assertIsNone(s.official_collect_candidate(NS(chat=QQ_CHAT, spoken_text="看这个", images=[str(small_meme)], meme_image=True)))
        self.assertIsNone(s.official_collect_candidate(NS(chat=QQ_CHAT, spoken_text="[表情:]", images=[str(tall_shot)], meme_image=True)))
        self.assertIsNone(s.official_collect_candidate(NS(chat=QQ_CHAT, spoken_text="", images=[str(small_meme)], meme_image=False)))
        self.assertEqual(s._COLLECT_MAX_BYTES, 12 * 1024 * 1024)
        real_stat = Path.stat
        fake_ok = NS(st_size=8 * 1024 * 1024, st_mode=real_stat(small_meme).st_mode)
        fake_big = NS(st_size=13 * 1024 * 1024, st_mode=real_stat(small_meme).st_mode)
        with patch.object(Path, "stat", lambda p: fake_ok if p == small_meme else real_stat(p)):
            self.assertEqual(s.official_collect_candidate(face_tag_msg), str(small_meme))
        with patch.object(Path, "stat", lambda p: fake_big if p == small_meme else real_stat(p)):
            self.assertIsNone(s.official_collect_candidate(face_tag_msg))

    async def test_imported_datetime_and_never_used_after_restart(self):
        older, _ = self.add("older", last="2026-10-07 15:49:00.310196")
        newer, _ = self.add("newer", last="2026-10-26 08:53:16.280580")
        unused, _ = self.add("unused", last=None)
        self.tool.close()
        self.tool.start()
        self.assertIn(unused, await self.tool.call(CHAT, "无语"))
        self.tool.db.execute("UPDATE stickers SET banned=1 WHERE hash=?", (unused,))
        self.assertIn(older, await self.tool.call(CHAT, "无语"))
        values = {row["hash"]: row["used_at"] for row in self.tool.available(CHAT, 1000)}
        self.assertIsNone(self.tool.db.execute("SELECT last_used FROM stickers WHERE hash=?", (unused,)).fetchone()[0])
        self.assertLess(values[older], values[newer])

    async def test_chat_repeat_usage_and_restart(self):
        hash, _ = self.add("one")
        with patch.object(s.time, "time", return_value=1000):
            self.assertIn(hash, await self.tool.call(CHAT, "无语"))
            _, shown = await self.tool.resolve(CHAT, hash)
            self.assertEqual(shown, "[表情包：无语,无奈]")
            self.assertIsNone(await self.tool.resolve(CHAT, hash))
        self.tool.close()
        self.tool.start()
        row = self.tool.db.execute("SELECT * FROM stickers").fetchone()
        self.assertEqual((row["used"], row["last_used"]), (1, 1000))
        with patch.object(s.time, "time", return_value=1599):
            self.assertIn("用文字", await self.tool.call(CHAT, "无语"))
            self.assertIn(hash, await self.tool.call("napcat:GroupMessage:456", "无语"))
        with patch.object(s.time, "time", return_value=1600):
            self.assertIn(hash, await self.tool.call(CHAT, "无语"))

    async def test_bans_apply_to_picking_and_media(self):
        banned, _ = self.add("banned", banned=1)
        blocked, _ = self.add("blocked", own=1)
        runtime.cfg["sticker"]["blocked_hashes"] = [blocked]
        self.assertIn("用文字", await self.tool.call(CHAT, "无语"))
        for hash in (banned, blocked):
            self.assertIsNone(await self.tool.resolve(CHAT, hash))

    def test_full_library_replaces_lru_and_preserves_own(self):
        own, _ = self.add("own", own=1)
        old, _ = self.add("old", last=1)
        fresh, _ = self.add("fresh", last=2)
        old_file = Path(self.tool.db.execute("SELECT path FROM stickers WHERE hash=?", (old,)).fetchone()[0])
        new, _ = self.add("new")
        self.assertEqual({r[0] for r in self.tool.db.execute("SELECT hash FROM stickers")}, {own, fresh, new})
        self.assertFalse(old_file.exists())
        runtime.cfg["sticker"]["max_count"] = 1
        refused, _ = self.add("refused")
        self.assertFalse(self.tool.has(refused))

    async def test_collection_json_filter_dedup_and_switches(self):
        path = self.root / "incoming.png"
        path.write_bytes(png())
        msg = NS(chat=CHAT)
        for text in ('{"ok":false,"description":"真人照片"}', 'not json'):
            self.vision.return_value.completion_text = text
            await self.tool.collect(msg, path)
            self.assertEqual(self.tool.db.execute("SELECT count(*) FROM stickers").fetchone()[0], 0)
        self.assertEqual(s.vision_description('```json\n{"ok":true,"description":"无语,无奈"}\n```'), "无语,无奈")
        desc, detail = s.vision_analysis(
            '{"scene":"一只白猫翻白眼叹气","text":"就这样吧","ok":true,"description":"无语,无奈,摆烂"}'
        )
        self.assertEqual(desc, "无语,无奈,摆烂")
        self.assertEqual(detail, "画面：一只白猫翻白眼叹气，图字：就这样吧")
        self.vision.return_value.completion_text = '{"scene":"猫猫无奈摊手","text":"","ok":true,"description":"无语,无奈"}'
        self.vision.reset_mock()
        hash = hashlib.sha256(path.read_bytes()).hexdigest()
        runtime.cfg["sticker"]["blocked_hashes"] = [hash]
        await self.tool.collect(msg, path)
        self.vision.assert_not_awaited()
        runtime.cfg["sticker"]["blocked_hashes"] = []
        runtime.cfg["vision_provider_ids"] = []
        await self.tool.collect(msg, path)
        self.vision.assert_not_awaited()
        runtime.cfg["vision_provider_ids"] = ["vision"]
        await asyncio.gather(self.tool.collect(msg, path), self.tool.collect(msg, path))
        self.assertEqual(self.vision.await_count, 1)
        self.assertEqual(Path(self.tool.db.execute("SELECT path FROM stickers").fetchone()[0]).read_bytes(), png())
        runtime.cfg["sticker"]["collect"] = False
        await self.tool.collect(msg, path)
        self.assertEqual(self.vision.await_count, 1)
        picked_out = await self.tool.call(CHAT, "无语")
        self.assertIn("画面：猫猫无奈摊手", picked_out)

    async def test_ban_sticker_by_last_sent_and_hash_and_protect_own(self):
        runtime.cfg["sticker"]["max_count"] = 5
        bad, _ = self.add("bad_photo", "围观,看戏")
        other, _ = self.add("other_meme", "无语,无奈")
        own_id, _ = self.add("own_meme", "开心,得意", own=1)
        bad_file = Path(self.tool.db.execute("SELECT path FROM stickers WHERE hash=?", (bad,)).fetchone()[0])
        self.assertTrue(bad_file.is_file())
        with patch.object(s.time, "time", return_value=2_000_000_000.0):
            self.assertIsNotNone(await self.tool.resolve(CHAT, bad))
        ban_last = await self.tool.call(CHAT, action="ban", reason="群友指出是普通照片")
        self.assertIn("已永久禁用", ban_last)
        self.assertIn(bad[:10], ban_last)
        self.assertFalse(bad_file.exists())
        self.assertTrue(self.tool.has(bad))
        self.assertEqual(self.tool.db.execute("SELECT banned FROM stickers WHERE hash=?", (bad,)).fetchone()[0], 1)
        self.assertIsNone(await self.tool.resolve(CHAT, bad))
        self.assertIn("用文字", await self.tool.call(CHAT, "围观"))
        # 禁止重复收录已 ban 的同图
        src_again = self.root / "bad_again.png"
        src_again.write_bytes(png() + b"bad_photo")
        self.vision.reset_mock()
        await self.tool.collect(NS(chat=CHAT), src_again)
        self.vision.assert_not_awaited()
        # 按前 10 位哈希禁用另一张
        ban_prefix = await self.tool.call(CHAT, action="ban", sticker_hash=other[:10])
        self.assertIn("已永久禁用", ban_prefix)
        self.assertIn("之前就已经禁用", await self.tool.call(CHAT, action="ban", sticker_hash=other[:10]))
        # 专属表情不能在群里直接禁用
        self.assertIn("专属表情包", await self.tool.call(CHAT, action="ban", sticker_hash=own_id[:10]))
        self.assertEqual(self.tool.db.execute("SELECT banned FROM stickers WHERE hash=?", (own_id,)).fetchone()[0], 0)
        # 提示词与工具说明卫生检查
        from ling_core import grounding
        self.assertFalse(grounding._has_wording(s.StickerTool.description))
        self.assertNotIn("；", s.StickerTool.description)
        self.assertNotIn(";", s.StickerTool.description)

    def test_raw_image_indices(self):
        raw = {"message": [{"type": "text", "data": {}}, *[
            {"type": "image", "data": d} for d in ({"sub_type": 0}, {"sub_type": 1},
                                                     {"summary": "[动画表情]"}, {"sub_type": "1"})]]}
        self.assertEqual(s.image_indices(raw), [1, 2, 3])
        self.assertEqual(s.image_indices({"message": "[CQ:image,file=x]"}), [])

    def test_migration_readonly_and_idempotent(self):
        old = self.root / "old"
        (old / "emoji").mkdir(parents=True)
        (old / "emoji/own.gif").write_bytes(b"old gif")
        (old / "ling_own_stickers.json").write_text('{"own":"ling-sticker-01"}', "utf-8")
        with sqlite3.connect(old / "MaiBot.db") as db:
            db.execute("CREATE TABLE images(image_hash,description,query_count,last_used_time,image_type,is_banned)")
            db.executemany("INSERT INTO images VALUES (?,?,3,100,'EMOJI',?)", [("own", "无语,累", 0), ("ban", "笑死", 1), ("lost", "困", 0)])
        db.close()
        before = (old / "MaiBot.db").read_bytes()
        self.assertEqual(migrate(old, self.root), {"imported": 1, "existing": 0, "missing_file": 1})
        self.assertEqual(migrate(old, self.root)["existing"], 1)
        self.assertEqual((old / "MaiBot.db").read_bytes(), before)
        row = self.tool.db.execute("SELECT * FROM stickers WHERE hash='own'").fetchone()
        self.assertEqual((row["description"], row["own"], row["used"], row["last_used"]), ("无语,累", 1, 3, 100))
        self.assertEqual(Path(row["path"]).read_bytes(), b"old gif")
