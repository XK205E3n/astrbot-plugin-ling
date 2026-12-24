"""绘图离线测试：假宿主、内存响应和临时 SQLite，不起宿主、不联网。"""
import numpy  # noqa: F401  记忆模块要用；必须在 patch.dict(sys.modules) 之前导入，否则恢复时被移除、再也加载不了
import asyncio
import base64
import importlib
import io
import json
import sys
import tempfile
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import httpx
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))


@dataclass
class FunctionTool:
    name: str
    description: str
    parameters: dict
    active: bool = True


class APIError(Exception):
    pass


runtime = NS(tool_active=lambda _: True, media={}, context_blocks=[], cfg={}, wake=Mock(), send=AsyncMock(), chat_of=lambda c: c)
# voice 也换成替身：工具包会经由看视频的代码导入它，真导入会绑到这里的假 runtime 上，test_voice 再拿就是坏的。
stubs = {"ling_core.runtime": runtime, "ling_core.session": NS(current=Mock(), session_id=str), "ling_core.voice": NS(),
         "astrbot": NS(), "astrbot.api": NS(), "astrbot.core.agent": NS(),
         "astrbot.api.message_components": NS(Image=NS(fromFileSystem=lambda p: p), Reply=lambda **kw: kw),
         "astrbot.core": NS(logger=Mock()), "astrbot.core.agent.tool": NS(FunctionTool=FunctionTool),
         "astrbot.core.exceptions": NS(ProviderNotFoundError=LookupError, EmptyModelOutputError=ValueError), "openai": NS(APIError=APIError)}
stubs["astrbot"].api = stubs["astrbot.api"]
stubs["astrbot.api"].message_components = stubs["astrbot.api.message_components"]
with patch.dict(sys.modules, stubs):
    d = importlib.import_module("ling_core.tools.draw")
    p = importlib.import_module("ling_core.tools.draw_provider")
    Store = importlib.import_module("ling_core.tools.draw_store").Store
    gallery = importlib.import_module("ling_core.tools.gallery")
    search = importlib.import_module("ling_core.tools.search")
from ling_core.transcript import Msg, Transcript


def png(size=(8, 8), fmt="PNG"):
    out = io.BytesIO()
    Image.new("RGB", size, (10, 20, 30)).save(out, fmt)
    return out.getvalue()


class PromptTests(unittest.TestCase):
    def test_anchor_keeps_unrelated_words_and_uses_first_ling_image(self):
        text = d.image_prompt("画迷你裙的你自己，和你们、小翎无关", True, ["identity", "wardrobe"])
        self.assertIn("要求：画迷你裙的第2张图里的角色（翎），和你们、小翎无关", text)
        self.assertIn("这张里的衣服不用", text)
        self.assertIn("翎只画一次", text)
        self.assertEqual(d.anchor_self("画你自己"), "画你自己")

    def test_style_last_image_and_total_people(self):
        roles = d.chat_roles("角色|物件:红方巾，系脖子上|地点:天台|画风")
        text = d.image_prompt("用最后一张画风", True, ["identity"], [""] * 4, roles, people=2)
        self.assertIn("要求：用第5张画风", text)
        self.assertIn("时间、天气、光线和色调以画风参考为准", text)
        self.assertIn("红方巾，系脖子上", text)
        self.assertIn("一共2个人", text)

    def test_ai_before_ling_and_never_duplicate_characters(self):
        text = d.image_prompt("翎和鲸鱼娘", False, ["identity"], ["白发龙角"], [],
                              [("鲸鱼娘", "views", "蓝发鲸鱼尾"), ("鲸鱼娘", "faces", "")])
        self.assertIn("第2到第3张都是同一个角色", text)
        self.assertIn("第4张图里的角色（翎）", text)
        self.assertIn("白发龙角", text)
        self.assertIn("蓝发鲸鱼尾", text)

    def test_sort_and_replace_full_body_even_when_both_selected(self):
        refs = [{"id": i, "reference_kind": k} for i, k in ((d.FULL_IDENTITY, "identity"),
                (d.HEAD_IDENTITY, "identity"), ("coat", "wardrobe"), ("hair", "hair"))]
        sheets = {"a-face": ({"id": "a"}, {"part": "faces"}), "a-view": ({"id": "a"}, {"part": "views"})}
        ai, ling = d.ordered_refs(["hair", "a-face", d.FULL_IDENTITY, "coat", "a-view", d.HEAD_IDENTITY], refs, sheets, False)
        self.assertEqual(ai, ["a-view", "a-face"])
        self.assertEqual(ling, [d.HEAD_IDENTITY, "coat", "hair"])
        self.assertEqual(d.ordered_refs([d.FULL_IDENTITY], refs, {}, False)[1], [d.FULL_IDENTITY])
        self.assertEqual(d.ordered_refs([d.FULL_IDENTITY], refs, {}, True)[1], [d.HEAD_IDENTITY])

    def test_wuhan_seasons_and_standard_dimensions(self):
        self.assertEqual([d.season(m) for m in (2, 3, 9, 10, 12)], ["冬", "春", "夏", "秋", "冬"])
        self.assertEqual(d.PARAMETERS["properties"]["size"]["enum"], ["1024x1024", "1536x1024", "1024x1536"])


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def provider(self, handler):
        provider = p.ImagesProvider("https://example.test/v1", "fake-key", model="m", transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(provider.close)
        return provider

    async def test_generations_and_edits_protocol(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png()).decode()}]})
        provider = await self.provider(handler)
        result = await provider.generate("鸟", "1024x1024")
        await provider.generate("换角色", "1536x1024", [png(), png()], quality="high")
        self.assertEqual((result.width, result.height), (8, 8))
        self.assertEqual(calls[0].url.path, "/v1/images/generations")
        self.assertEqual(json.loads(calls[0].content)["quality"], "medium")
        self.assertEqual(calls[1].url.path, "/v1/images/edits")
        self.assertEqual(calls[1].content.count(b'name="image[]"'), 2)

    async def test_rejections_and_malformed_responses(self):
        for status, body, rejected in ((400, '{"error":{"code":"upstream_text_reply","message":"生成的图片可能违反了我们的内容政策"}}', True),
                                       (200, '{"error":"content_policy_violation"}', True), (502, "bad gateway", False), (200, "{}", False)):
            provider = await self.provider(lambda r: httpx.Response(status, text=body))
            with self.assertRaises(p.DrawError) as caught:
                await provider.generate("x", "1024x1024")
            self.assertEqual(caught.exception.rejected, rejected)

    async def test_prefer_larger_url_original(self):
        provider = await self.provider(lambda r: httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png()).decode(), "url": "https://image.test/x"}]}))
        provider._download = AsyncMock(return_value=p.ImageResult(png((16, 9)), "image/png", 16, 9))
        result = await provider.generate("x", "1536x1024")
        self.assertEqual((result.width, result.height), (16, 9))

    def test_large_chat_reference_and_gif(self):
        converted = p.to_reference(png((4200, 6000)))
        _, w, h = p.inspect_image(converted)
        self.assertEqual(h, 4096)
        self.assertLess(w * h, 20_000_000)
        self.assertEqual(p.inspect_image(p.to_reference(png(fmt="GIF")))[0], "image/png")
        self.assertEqual(p.to_reference(png()), png())

    async def test_animated_asks_for_gif_and_keeps_it(self):
        calls = []
        def handler(request):
            calls.append(json.loads(request.content))
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png(fmt="GIF")).decode()}]})
        provider = await self.provider(handler)
        result = await provider.generate("摇尾巴的鲸鱼", "1024x1024", animated=True)
        await provider.generate("鸟", "1024x1024")
        self.assertEqual([c["output_format"] for c in calls], ["gif", "png"])
        self.assertEqual(result.mime, "image/gif")
        big = p.ImageResult(png(fmt="GIF") + b"\0" * (10 * 1024 * 1024), "image/gif", 8, 8)
        self.assertIs(p.shrink_for_chat(big), big)

    def test_chat_jpeg_preserves_dimensions(self):
        result = p.ImageResult(png() + b"\0" * (10 * 1024 * 1024), "image/png", 8, 8)
        small = p.shrink_for_chat(result)
        self.assertEqual((small.mime, small.width, small.height), ("image/jpeg", 8, 8))


class FlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        runtime.data_dir = Path(tmp.name)
        schema = json.loads((Path(__file__).resolve().parents[1] / "plugins/ling_core/_conf_schema.json").read_text("utf-8"))
        self.cfg = {k: v["default"] for k, v in schema["draw"]["items"].items()}
        self.cfg.update(api_key="fake-key", same_prompt_attempts=2, delay_seconds=0)
        runtime.cfg = {"draw": self.cfg, "provider_id": "configured", "shadow": False}
        runtime.context = NS(llm_generate=AsyncMock(return_value=NS(role="assistant", completion_text="新要求")))
        runtime.transcript = Transcript(runtime.data_dir / "chat.db")
        self.addCleanup(runtime.transcript.db.close)
        runtime.wake, runtime.send = Mock(), AsyncMock(return_value=True)
        self.tool = d.DrawTool()
        self.tool.start()
        self.tool._worker.cancel()
        await asyncio.gather(self.tool._worker, return_exceptions=True)
        self.addAsyncCleanup(self.tool.close)
        for n in range(1, 6):
            runtime.transcript.add(Msg("g", str(n), time.time(), "u", "小明", "画鸟"))

    async def submit(self, request="1", **kw):
        with patch.object(self.tool, "_images", AsyncMock(return_value=([], [], {}))):
            return await self.tool.call("g", request_msg_id=request, prompt="画鸟", **kw)

    def row(self):
        return self.tool._store.find("g", "1")

    async def test_she_is_told_what_is_still_being_drawn(self):
        self.assertNotIn("之前提交还在画", json.loads(await self.submit()))
        second = json.loads(await self.submit("2"))
        self.assertEqual([(x["给"], x["content"]) for x in second["之前提交还在画"]], [("小明", "画鸟")])
        self.assertIn("会收到几张", second["结果"])
        listed = json.loads(await self.tool.call("g", action="recent"))
        self.assertEqual(len(listed["还在画"]), 2)
        self.tool._store.update(self.row()["id"], state="ready")
        self.assertEqual(len(json.loads(await self.tool.call("g", action="recent"))["还在画"]), 1)

    async def test_webui_cooldown_exemption_and_hd_switch(self):
        self.cfg["cooldown_seconds"] = 60
        self.assertIn("draw_id", json.loads(await self.submit()))
        self.assertIn("间隔", await self.submit("2"))
        self.cfg["unlimited_users"] = ["u"]
        self.assertIn("draw_id", json.loads(await self.submit("2")))
        self.cfg["hd_enabled"] = False
        self.assertIn("高清生图已关闭", await self.submit("3", hd=True))
        self.assertIsNone(self.tool._store.find("g", "3"))

    async def test_group_generation_requires_current_request_and_not_other_target(self):
        from contextvars import ContextVar
        from ling_core import platform
        chat = "qqbot:GroupMessage:G1"
        platform._groups["test"] = "G1"
        self.addCleanup(platform._groups.pop, "test", None)
        runtime.cfg["names"] = ["翎"]
        msgs = [Msg(chat, "1", 1, "u", "群友", "画个你自己"),
                Msg(chat, "2", 2, "u", "群友", "@其他bot 画个猫", mentions=["other"]),
                Msg(chat, "3", 3, "u", "群友", "@翎", at_self=True, spoken_text=""),
                Msg(chat, "4", 4, "u", "群友", "不在本轮的老消息")]
        with patch.object(runtime, "request_messages", ContextVar("test_ids", default=frozenset({"1", "2"})), create=True):
            for m in msgs:
                runtime.transcript.add(m)
            # 明确 @ 其他对象的不代接
            self.assertIn("其他对象", await self.tool.call(chat, request_msg_id="2", prompt="猫"))
            # 不在本轮的新消息表里的不提交
            self.assertIn("未提交", await self.tool.call(chat, request_msg_id="4", prompt="旧图"))
            # 本轮群友接话没 @ 她也放行
            runtime.cfg["shadow_groups"] = ["test"]          # 黑名单里的群只记日志
            self.assertIn("影子模式", await self.tool.call(chat, request_msg_id="1", prompt="你自己"))
            self.assertEqual(self.tool._store.pending_count(chat), 0)
            runtime.cfg["shadow_groups"] = []
            self.assertIn("draw_id", await self.tool.call(chat, request_msg_id="1", prompt="你自己"))
            self.assertEqual(self.tool._store.pending_count(chat), 1)

    async def test_identity_dedup_queue_and_rolling_limits(self):
        result = json.loads(await self.submit())
        self.assertEqual(result["ahead"], 0)
        self.assertEqual((self.row()["user"], self.row()["name"], self.row()["request"]), ("u", "小明", "1"))
        self.assertIn("不要重复画", await self.submit())
        self.assertEqual(json.loads(await self.submit("2"))["ahead"], 1)
        await self.submit("3")
        self.tool._store.update(self.row()["id"], state="failed")        # 没画成的不计入
        self.assertEqual(self.tool._store.used_since(time.time() - 86400, user="u"), 2)
        self.cfg["per_user_24h"] = 2
        self.assertIn("限额", await self.submit("4"))
        self.cfg["unlimited_users"] = ["u"]
        self.assertEqual(json.loads(await self.submit("4"))["ahead"], 2)   # 排队不设上限

    async def test_retry_preserves_origin_and_only_one_extra_round(self):
        await self.submit()
        row = self.row()
        self.tool._store.update(row["id"], state="rejected", refs='["refs/original.png"]')
        self.cfg["per_user_24h"] = 1
        await self.submit("2")
        result = json.loads(await self.submit("5", retry_of=row["id"]))
        retry = self.tool._store.get(result["draw_id"])
        self.assertEqual((retry["user"], retry["request"], retry["refs"]), ("u", "1", '["refs/original.png"]'))
        self.assertIn("不要重复画", await self.submit(retry_of=row["id"]))
        self.tool._store.update(retry["id"], state="rejected")
        self.assertIn("不能再重画", await self.submit(retry_of=retry["id"]))
        self.assertIn("不能再重画", await self.tool.call("other", retry_of=row["id"], prompt="x"))

    async def test_animated_request_skips_hd_and_reaches_the_provider(self):
        result = json.loads(await self.submit(animated=True, hd=True))
        self.assertIn("动图", result["结果"])
        row = self.row()
        self.assertEqual(row["size"], "1024x1024+gif")
        provider = NS(generate=AsyncMock(return_value=p.ImageResult(png(fmt="GIF"), "image/gif", 8, 8)), close=AsyncMock())
        with patch.object(d, "ImagesProvider", return_value=provider):
            await self.tool._process(row)
        call = provider.generate.call_args
        self.assertEqual((call.args[1], call.kwargs["animated"], call.kwargs["quality"]), ("1024x1024", True, "medium"))
        self.assertTrue((self.tool.root / f"results/{row['id']}.gif").exists())
        self.assertIn("动图", self.tool._shown(row))

    async def test_hd_downgrade_and_error_rewrite_counts(self):
        row = {"prompt": "画鸟", "size": "1536x1024@high", "session": "g"}
        provider = NS(generate=AsyncMock(side_effect=[p.DrawError("http_502"), p.ImageResult(png(), "image/png", 8, 8)]))
        await self.tool._generate(row, [], provider, self.cfg)
        self.assertEqual([c.kwargs["quality"] for c in provider.generate.call_args_list], ["high", "medium"])
        provider.generate = AsyncMock(side_effect=p.DrawError("http_502"))
        row["size"] = "1024x1024"
        with self.assertRaises(p.DrawError):
            await self.tool._generate(row, [], provider, self.cfg)
        self.assertEqual(provider.generate.await_count, 3)
        self.assertEqual(runtime.context.llm_generate.await_count, 2)
        self.assertEqual(provider.generate.call_args_list[-1].args[0], "新要求")

    async def test_policy_retries_do_not_rewrite_and_wake_for_compliance(self):
        await self.submit()
        provider = NS(generate=AsyncMock(side_effect=p.DrawError("内容拒绝", rejected=True)), close=AsyncMock())
        with patch.object(d, "ImagesProvider", return_value=provider):
            await self.tool._process(self.row())
        self.assertEqual(provider.generate.await_count, 2)
        runtime.context.llm_generate.assert_not_awaited()
        reason = runtime.wake.call_args.args[1]
        self.assertIn("retry_of=", reason)
        self.assertIn("回复 #1", reason)
        self.assertIn("小明", reason)

    async def test_resolver_scope_delivery_and_fallback(self):
        await self.submit()
        row = self.row()
        (self.tool.root / f"results/{row['id']}.png").write_bytes(png())
        self.tool._store.update(row["id"], state="ready")
        self.assertIsNone(await self.tool.resolve("other", row["id"]))
        await self.tool.resolve("g", row["id"])
        self.assertEqual(self.row()["delivered"], 0)         # 解析媒体不是发送。
        with patch.object(d, "DELIVERY_FALLBACK", 0):
            await self.tool._fallback(row)
            runtime.send.assert_awaited_once()
            await self.tool._fallback(row)
        part, shown = await self.tool.resolve("g", row["id"])
        self.assertTrue(part.endswith(".png"))
        self.assertIn("画鸟", shown)

    async def test_status_reads_existing_tasks_without_resetting_or_generating(self):
        await self.submit()
        row = self.row()
        before = self.tool._store.db.total_changes
        result = json.loads(await self.tool.call("g", action="status", draw_id=row["id"]))
        self.assertEqual(result["tasks"][0]["state"], "排队中")
        self.assertEqual(self.tool._store.db.total_changes, before)
        self.assertEqual(self.row()["state"], "queued")
        self.assertEqual(json.loads(await self.tool.call("other", action="status"))["tasks"], [])
        runtime.send.assert_not_awaited()

    async def test_shadow_resend_and_fallback_never_mark_sent(self):
        await self.submit()
        row = self.row()
        (self.tool.root / f"results/{row['id']}.png").write_bytes(png())
        self.tool._store.update(row["id"], state="ready")
        runtime.cfg["shadow"] = True
        runtime.send.return_value = False
        self.assertIn("没有实际发送", await self.tool.call("g", action="resend", draw_id=row["id"]))
        await self.tool._fallback(row)
        self.assertEqual(self.row()["delivered"], 0)
        self.assertEqual(runtime.send.await_count, 1)

    async def test_multi_image_rest_explicit_index_and_partial_failure(self):
        path = runtime.data_dir / "one.png"
        path.write_bytes(png())
        runtime.transcript.add(Msg("g", "pics", time.time(), "u", "小明", "[图片][图片：白发龙角的少女。背景是山][图片]", images=[str(path)] * 3))
        client = NS(ClientTimeout=lambda **kw: None, ClientSession=lambda **kw: AsyncMock(), ClientError=ConnectionError)
        with patch.dict(sys.modules, {"aiohttp": client}):
            images, descs, taken = await self.tool._images("g", "pics", "pics")
            self.assertEqual((len(images), len(descs), taken), (3, 2, {"pics": 2}))
            self.assertEqual(descs, ["白发龙角的少女", ""])
            self.assertEqual(len((await self.tool._images("g", "", "pics#2"))[0]), 1)
            self.assertEqual(len((await self.tool._images("g", "pics#2", "pics"))[0]), 3)
            runtime.transcript.recent("g")[-1].images.append(str(path) + ".missing")
            with self.assertRaises(p.DrawError):
                await self.tool._images("g", "", "pics#1")

    async def test_store_expiry_restart_and_rolling_window(self):
        await self.submit()
        ident = self.row()["id"]
        self.tool._store.update(ident, created=time.time() - 86401)
        self.assertEqual(self.tool._store.used_since(time.time() - 86400, user="u"), 0)
        self.tool._store.close()
        self.tool._store = Store(self.tool.root / "draws.sqlite3")
        self.assertEqual(self.row()["state"], "failed")
        self.assertEqual(self.tool._store.expire(time.time()), [ident])
        self.assertEqual(self.row()["state"], "expired")

    async def test_failed_image_slot_does_not_change_reference_number(self):
        path = runtime.data_dir / "second.png"
        path.write_bytes(png())
        runtime.transcript.add(Msg("g", "partial", time.time(), "u", "小明",
                                   "[图片未读取][图片：第二张的说明]", images=["", str(path)]))
        client = NS(ClientTimeout=lambda **kw: None, ClientSession=lambda **kw: AsyncMock(), ClientError=ConnectionError)
        with patch.dict(sys.modules, {"aiohttp": client}):
            images, descs, _ = await self.tool._images("g", "", "partial#2")
            self.assertEqual(len(images), 1)
            self.assertEqual(descs, ["第二张的说明"])
            with self.assertRaisesRegex(p.DrawError, "指定的图片未读取"):
                await self.tool._images("g", "", "partial#1")

    async def test_completion_wake_and_second_rejection(self):
        await self.submit()
        row = self.row()
        provider = NS(generate=AsyncMock(return_value=p.ImageResult(png(), "image/png", 8, 8)), close=AsyncMock())
        with patch.object(d, "ImagesProvider", return_value=provider):
            await self.tool._process(row)
        self.assertIn(f"[图 draw:{row['id']}]", runtime.wake.call_args.args[1])
        self.assertTrue(self.tool._path(row["id"]).is_file())
        runtime.send.assert_not_awaited()
        self.tool._store.update(row["id"], state="rejected")
        retry_id = json.loads(await self.submit(retry_of=row["id"]))["draw_id"]
        provider.generate = AsyncMock(side_effect=p.DrawError("内容拒绝", rejected=True))
        with patch.object(d, "ImagesProvider", return_value=provider):
            await self.tool._process(self.tool._store.get(retry_id))
        self.assertNotIn("retry_of=", runtime.wake.call_args.args[1])
        self.assertIn("这张画不了", runtime.wake.call_args.args[1])

    async def test_rewrite_unavailable_still_exhausts_three_image_attempts(self):
        runtime.context.llm_generate.side_effect = TimeoutError
        provider = NS(generate=AsyncMock(side_effect=p.DrawError("http_502")))
        with self.assertRaises(p.DrawError):
            await self.tool._generate({"prompt": "鸟", "size": "1024x1024", "session": "g"}, [], provider, self.cfg)
        self.assertEqual(provider.generate.await_count, 3)


if __name__ == "__main__":
    unittest.main()
