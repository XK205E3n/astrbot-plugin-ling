"""相册离线测试：沿用画图的假宿主，只读临时文件和 SQLite。"""
import hashlib
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from test_draw import gallery as g, runtime
from ling_core.transcript import Msg, Transcript

CHAT = "napcat:GroupMessage:123"
NOW = datetime(2026, 10, 4, 14, tzinfo=g.TZ).timestamp()
H = 3600


class GalleryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        runtime.data_dir = Path(tmp.name)
        schema = json.loads((Path(__file__).resolve().parents[1] / "plugins/ling_core/_conf_schema.json").read_text("utf-8"))
        self.cfg = {k: v["default"] for k, v in schema["gallery"]["items"].items()}
        runtime.cfg = {"gallery": self.cfg}
        runtime.transcript = Transcript(runtime.data_dir / "chat.db")
        self.addCleanup(runtime.transcript.db.close)
        self.photos = []
        for kind, n in (("selfie", 4), ("life", 3), ("pov", 4), ("reference", 2), ("sticker", 1)):
            for i in range(n):
                ident = f"{kind}-{i}"
                data = b"\x89PNG\r\n\x1a\n" + ident.encode()
                p = dict(id=ident, kind=kind, file=f"art/{ident}.png", sha256=hashlib.sha256(data).hexdigest(),
                         reference_kind=("hair" if i == 0 else "wardrobe") if kind == "reference" else "",
                         scene="home" if i % 2 == 0 else "outing", topics=["food"] if i % 2 == 0 else ["scenery"],
                         content=ident + " 的画面", memory=ident + " 的记忆", when="", where="武汉", outfit="",
                         reply=kind != "sticker", proactive=kind not in ("reference", "sticker"))
                self.photos.append(p)
                path = runtime.data_dir / "gallery" / p["file"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        self.registry = runtime.data_dir / "registry.json"
        self.save()
        for target, attr, value in ((g, "REGISTRY_PATH", self.registry), (g.time, "time", NOW)):
            patcher = patch.object(target, attr, value if attr != "time" else lambda: self.now)
            patcher.start()
            self.addCleanup(patcher.stop)
        g.read_gallery.cache_clear()
        self.addCleanup(g.read_gallery.cache_clear)
        self.now, self.n = NOW, 0
        self.tool = g.GalleryTool()
        self.tool.start()
        self.addCleanup(self.tool.close)

    def save(self):
        self.registry.write_text(json.dumps({"photos": self.photos}), "utf-8")
        g.read_gallery.cache_clear()

    async def call(self, chat=CHAT, request=None, user="friend", deliver=True, **kw):
        self.n += 1
        request = str(self.n) if request is None else request
        if request:
            runtime.transcript.add(Msg(chat, request, self.now, user, "群友", "看看照片"))
        result = json.loads(await self.tool.call(chat, request_msg_id=request, **kw))
        if deliver and result["status"] == "selected":
            for p in result["photos"]:
                self.assertIsNotNone(await self.tool.resolve(chat, p["id"]))
        return result

    async def test_webui_repeat_and_context_windows(self):
        await self.call(photo_id="selfie-0")
        self.assertTrue(self.tool.recent_context(CHAT))
        self.cfg["context_enabled"] = False
        self.assertEqual(self.tool.recent_context(CHAT), "")
        self.cfg["context_enabled"] = True
        self.cfg["recent_context_hours"] = 1
        self.now += 2 * H
        self.assertEqual(self.tool.recent_context(CHAT), "")
        self.cfg["recent_context_hours"] = 3
        self.assertTrue(self.tool.recent_context(CHAT))
        self.assertEqual((await self.call(photo_id="selfie-0"))["status"], "all_recently_sent")
        self.cfg["repeat_window_hours"] = 1
        self.assertEqual((await self.call(photo_id="selfie-0"))["status"], "selected")

    def test_webui_daily_quota_timezone(self):
        from datetime import datetime, timezone
        now = datetime(2026, 10, 4, 7, 30, tzinfo=timezone.utc).timestamp()
        rows = [{"at": now - H, "proactive": True}]
        self.cfg.update(proactive_enabled=True, proactive_per_day=1, proactive_min_gap_hours=0)
        self.cfg["timezone"] = "Asia/Shanghai"
        self.assertEqual(self.tool.proactive_block(rows, now), "daily_limit")
        self.cfg["timezone"] = "America/Los_Angeles"
        self.assertEqual(self.tool.proactive_block(rows, now), "")

    async def test_kind_filters_and_never_stickers(self):
        for kind, allowed in g.KINDS.items():
            result = await self.call(kind=kind, deliver=False)
            self.assertIn(result["photos"][0]["kind"], allowed)
        self.assertEqual((await self.call(photo_id="sticker-0"))["status"], "no_match")

    async def test_relax_topic_then_scene_but_keep_kind(self):
        result = await self.call(kind="selfie", scene="home", topic="night")
        self.assertEqual(result["relaxed"], ["topic"])
        self.assertEqual(result["photos"][0]["scene"], "home")
        result = await self.call(kind="pov", scene="livehouse", topic="music")
        self.assertEqual(result["relaxed"], ["topic", "scene"])
        self.assertEqual(result["photos"][0]["kind"], "pov")
        self.assertEqual((await self.call(topic="hair"))["photos"][0]["id"], "reference-0")

    async def test_count_dedup_and_deferred_media(self):
        result = await self.call(kind="pov", count=3, request="same", deliver=False)
        self.assertEqual(len({p["id"] for p in result["photos"]}), 3)
        self.assertEqual(self.tool.history(CHAT), [])
        self.assertEqual((await self.call(request="same"))["status"], "already_handled")
        p = result["photos"][0]
        self.assertEqual(p["media"], f"[图 gallery:{p['id']}]")
        self.assertNotIn("file", p)
        self.assertIn("memory", p)
        self.assertIsNone(await self.tool.resolve("napcat:GroupMessage:456", p["id"]))
        self.assertIsNotNone(await self.tool.resolve(CHAT, p["id"]))
        self.assertIsNone(await self.tool.resolve(CHAT, p["id"]))

    async def test_repeat_hash_survives_window_and_restart(self):
        await self.call(photo_id="selfie-0")
        self.tool.close()
        self.tool.start()
        self.photos[1]["sha256"] = self.photos[0]["sha256"]
        self.save()
        self.now += 4 * H
        self.assertEqual((await self.call(photo_id="selfie-1"))["status"], "all_recently_sent")
        self.now += 21 * H
        self.assertEqual((await self.call(photo_id="selfie-0"))["status"], "selected")

    async def test_fixed_window_kind_and_partial_count(self):
        for i in range(3):
            self.now = NOW + i * H
            await self.call(kind="selfie")
        self.assertEqual((await self.call(kind="selfie"))["status"], "photo_rest")
        await self.call(kind="pov", count=2)
        result = await self.call(kind="pov", count=3)
        self.assertEqual(len(result["photos"]), 1)
        self.assertTrue(result["fewer_than_asked"])
        self.now = NOW + 4 * H
        self.assertEqual((await self.call(kind="selfie"))["status"], "selected")

    async def test_total_window_and_reference_categories(self):
        for kind in ("selfie", "life", "pov"):
            await self.call(kind=kind, count=3)
        await self.call(topic="hair")
        self.assertEqual((await self.call(topic="wardrobe"))["status"], "photo_rest")
        self.assertEqual(len(self.tool.quota(self.tool.history(CHAT), self.now)), 10)
        self.cfg.update(per_kind=1, per_window=20)
        self.assertEqual((await self.call(topic="wardrobe"))["status"], "selected")

    async def test_repeat_and_request_dedup_are_chat_local(self):
        for chat in (CHAT, "napcat:GroupMessage:456"):
            self.assertEqual((await self.call(chat=chat, request="same", photo_id="selfie-0"))["status"], "selected")

    async def test_blocked_groups_and_requester_in_group_or_private(self):
        self.cfg.update(blocked_groups=["999"], blocked_users=["blocked"])
        for chat, user, reason in (("napcat:GroupMessage:999", "friend", "group_blocked"),
                                   (CHAT, "blocked", "user_blocked"), ("napcat:FriendMessage:blocked", "blocked", "user_blocked")):
            self.assertEqual((await self.call(chat=chat, user=user))["detail"], reason)
        self.assertEqual((await self.call(request="", deliver=False))["status"], "no_request")
        self.assertEqual((await self.call(chat="napcat:FriendMessage:blocked", requested=False, request=""))["detail"], "user_blocked")

    async def test_when_flags_and_browse(self):
        p = self.photos[0]
        p["when"] = "2026-10-04 16:00"
        self.photos[1]["reply"] = False
        self.save()
        result = await self.call(action="browse", kind="selfie")
        self.assertEqual({c["id"] for c in result["photos"]}, {"selfie-2", "selfie-3"})
        self.assertEqual((await self.call(photo_id=p["id"]))["status"], "no_match")
        self.now += 2 * H
        await self.call(photo_id=p["id"])
        cards = (await self.call(action="browse", kind="selfie"))["photos"]
        self.assertFalse(next(c for c in cards if c["id"] == p["id"])["can_send_now"])

    async def test_proactive_switch_daily_gap_and_reference(self):
        self.assertEqual((await self.call(requested=False, request=""))["status"], "not_now")
        self.cfg["proactive_enabled"] = True
        self.photos[0]["proactive"] = False
        self.save()
        self.assertEqual((await self.call(photo_id="selfie-0", requested=False))["status"], "no_match")
        self.assertEqual((await self.call(photo_id="reference-0", requested=False))["status"], "no_match")
        self.assertEqual(len((await self.call(requested=False, count=3, request=""))["photos"]), 1)
        self.now += 7 * H
        self.assertEqual((await self.call(requested=False))["detail"], "daily_limit")
        self.cfg["proactive_per_day"] = 3
        self.now = NOW + H
        self.assertEqual((await self.call(requested=False))["detail"], "min_gap")
        self.now = NOW + 24 * H
        await self.call(requested=False)

    async def test_hash_check_and_three_hour_context(self):
        p = (await self.call(kind="pov", deliver=False))["photos"][0]
        path = runtime.data_dir / "gallery" / f"art/{p['id']}.png"
        original = path.read_bytes()
        path.write_bytes(b"changed")
        self.assertIsNone(await self.tool.resolve(CHAT, p["id"]))
        path.unlink()
        self.assertIsNone(await self.tool.resolve(CHAT, p["id"]))
        self.assertEqual(self.tool.recent_context(CHAT), "")
        path.write_bytes(original)
        _, shown = await self.tool.resolve(CHAT, p["id"])
        self.assertEqual(shown, f"[图片：翎的图库画作 {p['content'][:20]}]")
        text = self.tool.recent_context(CHAT)
        self.assertIn(p["memory"], text)
        self.assertIn("不是现实经历或拍摄记录", text)
        self.assertEqual(self.tool.recent_context("napcat:GroupMessage:456"), "")
        self.now += 3 * H + 1
        self.assertEqual(self.tool.recent_context(CHAT), "")
