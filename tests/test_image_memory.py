"""认图与记图离线测试：手写向量、假请求、临时文件，不启动宿主。"""
import asyncio
import hashlib
import importlib
import json
import tempfile
import unittest
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
from test_draw import Msg, Transcript, png, runtime, stubs

with patch.dict("sys.modules", stubs):
    r = importlib.import_module("ling_core.tools.remember")
    im = importlib.import_module("ling_core.memory.images")
from ops.migrate_image_labels import migrate

CHAT = "napcat:GroupMessage:123"


class ImageMemoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        modules = patch.dict("sys.modules", stubs)
        modules.start()
        self.addCleanup(modules.stop)
        package = patch.object(importlib.import_module("ling_core"), "runtime", runtime, create=True)
        package.start()
        self.addCleanup(package.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "cat.png"
        self.path.write_bytes(png())
        self.log = Transcript(self.root / "chat.db")
        self.addCleanup(self.log.db.close)
        self.log.add(Msg(CHAT, "ask", 1, "user", "群友", "记住这是团子"))
        self.log.add(Msg(CHAT, "photo", 1, "sender", "别人", "[图片：橘猫][图片：真人自拍]", images=[str(self.path)] * 2))
        cfg = {"provider_id": "embed", "model": "Qwen/Qwen3-VL-Embedding-8B", "blocked_users": []}
        p = patch.multiple(runtime, create=True, data_dir=self.root, transcript=self.log,
                           cfg={"image_memory": cfg}, request_messages=ContextVar("test_requests", default=frozenset({"ask"})))
        p.start()
        self.addCleanup(p.stop)
        self.tool = r.RememberTool()
        self.tool.start()
        self.addCleanup(self.tool.close)
        self.store = self.tool.store
        self.store.ready = True

    def test_threshold_margin_and_variant(self):
        for scores, result in [([("A", .74)], "A"), ([("A", .739)], ""),
                               ([("A", .8), ("B", .75)], "A"), ([("A", .8), ("B", .751)], ""),
                               ([("Grok", .8), ("grok（火星版）", .79), ("B", .71)], "Grok")]:
            self.assertEqual(im.judge(scores), result)
        self.assertEqual(im.base_name("Grok（火星版） [新]"), "Grok")
        for text in ("真人照片", "一名年轻女子", "coser", "照片里的男人"):
            self.assertTrue(im.REAL_PERSON.search(text))
        self.assertIsNone(im.REAL_PERSON.search("橘猫躺在沙发上"))

    async def test_cache_including_no_match_concurrent_and_restart(self):
        self.store.add(str(self.path), "团子", "member", vec=[1, 0])
        with patch.object(im, "embed", AsyncMock(return_value=np.array([0, 1], np.float32))) as embed:
            self.assertEqual(await asyncio.gather(*(self.store.recognize(str(self.path)) for _ in range(2))), ["", ""])
            self.store.db.close()
            self.tool.start()
            self.store = self.tool.store
            self.store.ready = True
            self.assertEqual(await self.store.recognize(str(self.path)), "")
            embed.assert_awaited_once()
        self.store.add(str(self.path), "新图", "member", vec=[0, 1])
        with patch.object(im, "embed", AsyncMock(return_value=np.array([0, 1], np.float32))):
            self.assertEqual(await self.store.recognize(str(self.path)), "新图")

    async def test_remember_requester_photo_refusal_forget_list(self):
        with patch.object(r, "embed", AsyncMock(return_value=np.array([1, 0], np.float32))) as embed:
            self.assertIn("真人", await self.tool.call(CHAT, "remember", "ask", "photo#2", "人"))
            self.assertIn("当面", await self.tool.call(CHAT, "remember", "photo", "photo", "团子"))
            runtime.cfg["image_memory"]["blocked_users"] = ["user"]
            self.assertIn("婉拒", await self.tool.call(CHAT, "remember", "ask", "photo", "团子"))
            runtime.cfg["image_memory"]["blocked_users"] = []
            for name in ("团子（家里版）", "团子"):
                self.assertIn("记住", await self.tool.call(CHAT, "remember", "ask", "photo", name))
            embed.assert_awaited_once()
        self.assertEqual(self.store.db.execute("SELECT user_id FROM refs").fetchone()[0], "user")
        self.assertEqual(self.store.labels(), ["团子"])
        self.assertIn("团子", await self.tool.call("other", "list"))
        self.store.add(str(self.path), "参考", "ai_chan_ref", vec=[1, 0])
        self.assertIn("忘掉", await self.tool.call(CHAT, "forget", "ask", name="团子"))
        self.assertEqual(self.store.db.execute("SELECT source FROM refs").fetchone()[0], "ai_chan_ref")
        self.assertIn("还没人", await self.tool.call(CHAT, "list"))

    async def test_caption_gap_and_failed_match_do_not_shift_remaining_labels(self):
        msg = Msg(CHAT, "batch", 1, "user", "群友",
                  "[图片未读取：原图已保存，描述未取得][图片：失败][图片：鲸]", images=["a", "b", "c"])
        with patch.object(self.store, "recognize", AsyncMock(side_effect=["猫", TimeoutError(), "鲸"])):
            await self.store.annotate(msg, [])
        self.assertEqual(msg.text, "[图片未读取：原图已保存，描述未取得。认得：猫][图片：失败][图片：鲸。认得：鲸]")

    async def test_annotation_skips_sticker_and_reference_signature_backfill(self):
        msg = self.log.find(CHAT, "photo")
        with patch.object(self.store, "recognize", AsyncMock(return_value="团子")) as recognize:
            await self.store.annotate(msg, [1])
            recognize.assert_awaited_once()
        self.assertEqual(msg.text, "[图片：橘猫。认得：团子][图片：真人自拍]")
        self.store.add(str(self.path), "团子", "member")
        with patch.object(im, "references", return_value=[(str(self.path), "翎", "ling_self_ref")]), \
                patch.object(im, "embed", AsyncMock(return_value=np.array([1, 0], np.float32))) as embed:
            await self.store.prepare()
            await self.store.prepare()
            embed.assert_awaited_once()
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM refs WHERE emb IS NULL").fetchone()[0], 0)
        photos = json.loads((im.ASSETS / "gallery.json").read_text("utf-8"))["photos"]
        self.assertEqual(sum((p["kind"] == "reference" and p["reference_kind"] in ("identity", "expression"))
                             or p["kind"] == "selfie" for p in photos), 4)
        self.assertFalse(any(p["kind"] in ("selfie", "life", "pov") or p["reference_kind"] == "place" for p in photos))

    def test_migration_readonly_and_idempotent(self):
        old = self.root / "old"
        assets = old / "a-memorix/images/assets/ab"
        assets.mkdir(parents=True)
        src = assets / "asset.bin"
        src.write_bytes(png())
        hash = hashlib.sha256(png()).hexdigest()
        labels = {"id": {"name": "团子（室内）", "content_hash": hash, "requester_id": "user", "created_at": 123}}
        labels["missing"] = dict(labels["id"], content_hash="missing")
        label_file = old / "ling_image_labels.json"
        label_file.write_text(json.dumps(labels), "utf-8")
        before = {p: p.read_bytes() for p in old.rglob("*") if p.is_file()}
        self.assertEqual(migrate(old, self.root), {"imported": 1, "existing": 0, "missing_file": 1})
        self.assertEqual(migrate(old, self.root)["existing"], 1)
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        row = self.store.db.execute("SELECT label,emb,path FROM refs").fetchone()
        self.assertEqual(row[:2], ("团子", None))
        self.assertEqual(Path(row[2]).read_bytes(), png())

    async def test_embedding_protocol_uses_host_provider_and_small_image(self):
        response = AsyncMock()
        response.__aenter__.return_value = response
        response.raise_for_status = Mock()
        response.json.return_value = {"data": [{"embedding": [3, 4]}]}
        http = AsyncMock()
        http.__aenter__.return_value = http
        http.post = Mock(return_value=response)
        provider = NS(provider_config={"embedding_api_base": "https://example.test/v1/", "embedding_api_key": "fake"})
        with patch.object(runtime, "context", NS(get_provider_by_id=Mock(return_value=provider)), create=True), \
                patch.object(im.aiohttp, "ClientSession", return_value=http):
            vec = await im.embed(str(self.path))
        args, kwargs = http.post.call_args
        self.assertEqual(args, ("https://example.test/v1/embeddings",))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer fake")
        self.assertTrue(kwargs["json"]["input"]["image"].startswith("data:image/png;base64,"))
        self.assertEqual(kwargs["json"]["model"], runtime.cfg["image_memory"]["model"])
        np.testing.assert_allclose(vec, [.6, .8])
