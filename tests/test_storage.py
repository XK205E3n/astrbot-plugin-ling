"""存档区离线测试：临时目录当存档根，判型、杀毒和审查模型都用替身，不联网。"""
import base64
import importlib
import io
import json
import sys
import tempfile
import unittest
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from PIL import Image

from test_draw import runtime, stubs, png

with patch.dict(sys.modules, stubs):
    storage = importlib.import_module("ling_core.tools.storage")
from ling_core import sandbox_io


def gif(frames=3):
    out = io.BytesIO()
    pictures = [Image.new("RGB", (8, 8), (i * 40, 0, 0)) for i in range(frames)]
    pictures[0].save(out, "GIF", save_all=True, append_images=pictures[1:], duration=100)
    return out.getvalue()


class StorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from ling_core import platform
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "data/images").mkdir(parents=True)
        (self.root / "data/images/a.png").write_bytes(png())
        platform._groups.update({"1": "G1", "2": "G2"})
        self.addCleanup(platform._groups.pop, "1", None)
        self.addCleanup(platform._groups.pop, "2", None)
        self.chat, self.other = "qqbot:GroupMessage:G1", "qqbot:GroupMessage:G2"
        self.msgs = {"m3": NS(msg_id="m3", name="甲", images=[str(self.root / "data/images/a.png")], forward_images=[])}
        self.config = {"shadow": True, "shadow_groups": [], "official": {"platform_id": "qqbot"}, "provider_id": "main",
                       "vision_provider_ids": ["vision"], "sandbox": {}}
        p = patch.multiple(runtime, create=True, cfg=self.config, data_dir=self.root / "data",
                           transcript=NS(find=lambda chat, mid: self.msgs.get(mid) if chat == self.chat else None),
                           request_messages=ContextVar("storage_current", default=frozenset()))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(lambda: [conn.close() for conn in storage._dbs.values()] and storage._dbs.clear())
        self.mime, self.clam = "image/png", 0
        self.verdict = '好的：{"verdict": "pass", "reason": "普通表情包"}'

        async def run(args, data, timeout):
            return (0, self.mime) if args[0] == "file" else (self.clam, "stdin: Eicar FOUND" if self.clam else "stdin: OK")
        self.image_review = AsyncMock(side_effect=lambda *a: self.verdict)
        self.text_review = AsyncMock(side_effect=lambda *a: self.verdict)
        for target, value in ((storage, {"ROOT": self.root / "archive", "_run": run, "before_lookup": AsyncMock(return_value="")}),
                              (storage.images, {"look": self.image_review}), (storage.video, {"look": self.text_review})):
            q = patch.multiple(target, **value)
            q.start()
            self.addCleanup(q.stop)
        for area in ("common", "chats"):   # 线上是两个挂载点，一直在
            (self.root / "archive" / area).mkdir(parents=True)
        self.tool = storage.StorageTool(draw=NS(file=lambda chat, ident: self.root / "data/images/a.png"))

    async def save(self, chat=None, **kw):
        out = json.loads(await self.tool.call(chat or self.chat, "save", **kw))
        return {**out["只给你看"], "said": out["能对外说"]}

    def listed(self, chat, area=""):
        return json.loads(self.tool.list(chat, area, ""))["只给你看"]

    async def test_chat_area_isolated_group_memes_may_go_public_private_never(self):
        done = await self.save(area="chat", source="m3", path="表情包/猫.png", note="群友的猫")
        self.assertTrue(done["saved"], done)
        self.assertIn("keep:" + done["id"], done["也能共用"])        # 第 1675 轮她照旧规则只存本群：结果里提醒能进收藏夹
        self.assertEqual((self.root / "archive/chats" / storage.chat_key(self.chat) / "表情包/猫.png").read_bytes(), png())
        self.assertEqual(self.listed(self.chat, "chat")["文件"][0]["path"], "表情包/猫.png")
        self.assertEqual(self.listed(self.other, "chat")["文件"], [])
        self.assertIsNotNone(await self.tool.resolve(self.chat, done["id"]))
        self.assertIsNone(await self.tool.resolve(self.other, done["id"]))
        self.assertIn("没有", await self.tool.call(self.other, "send", id=done["id"]))
        self.assertIn("keep:" + done["id"], await self.tool.call(self.chat, "send", id=done["id"]))
        self.assertIn("0.0MB / 1GB", json.dumps(storage.usage(self.chat), ensure_ascii=False))
        self.assertEqual(self.image_review.call_args.args[3], ["main"])    # 管理员定只用 DeepSeek：审图也走审查模型，不走带 Haiku 的识图链路
        self.assertNotIn("适不适合公用", self.image_review.call_args.args[0])
        # 管理员 11-07 定：群友的表情包可有限跨群，由翎决定、多审一道；私聊里的不公开。
        shared = await self.save(area="common", source="m3", path="表情包/通用 猫.png")
        self.assertTrue(shared["saved"], shared)
        self.assertNotIn("也能共用", shared)
        self.assertIn("适不适合公用", self.image_review.call_args.args[0])
        self.assertIsNotNone(await self.tool.resolve(self.other, shared["id"]))      # 收藏夹别的群也能发
        # 第 1679 轮：别的群里没写 area 只查了本群资料，没看见收藏夹的图。不写 area 现在两个区一起列。
        listed = json.loads(await self.tool.call(self.other, "list"))
        self.assertEqual([(f["区"], f["id"]) for f in listed["只给你看"]["文件"]], [("各群共用", shared["id"])])
        self.assertEqual(listed["能对外说"], "存着 1 样：「通用 猫」")
        self.assertIn("source=keep:", await self.tool.call(self.chat, "move", id=done["id"], path="表情包/猫.png", area="common"))
        self.assertIn("名字没变", await self.tool.call(self.chat, "move", id=done["id"], path="表情包/猫.png"))
        promoted = await self.save(area="common", source="keep:" + done["id"], path="表情包/升级.png")
        self.assertTrue(promoted["saved"], promoted)
        self.assertIn("适不适合公用", self.image_review.call_args.args[0])          # 从本聊天资料复制过去也一样审
        self.verdict = '{"verdict": "reject", "reason": "有群友昵称，只适合本群"}'
        self.assertIn("只适合本群", (await self.save(area="common", source="m3", path="表情包/群梗.png"))["reason"])
        self.config["shadow"] = False
        private = await self.save("napcat:FriendMessage:9", area="common", source="m3", path="x.png")
        self.assertIn("私聊", private["reason"])

    async def test_results_say_only_the_outcome_outside(self):
        # 11-07 管理员：「复制通道」「公用审查」「收藏夹里有了」这类内部说法别说出去，反馈报个名字就够了。
        done = await self.save(area="chat", source="m3", path="表情包/鲸鱼女仆_惊讶.png")
        copied = await self.save(area="common", source="keep:" + done["id"], path="表情包/鲸鱼女仆_惊讶.png")
        refused = await self.save(area="chat", source="m3", path="表情包/鲸鱼女仆_惊讶.png")
        sent = json.loads(await self.tool.call(self.chat, "send", id=copied["id"]))
        listed = json.loads(await self.tool.call(self.chat, "list"))
        self.assertEqual((done["said"], copied["said"], refused["said"]), ("存好了「鲸鱼女仆 惊讶」，只在这个聊天里能用", "存好了「鲸鱼女仆 惊讶」，各个群都能用", "没存成"))
        self.assertEqual(sent["只给你看"]["media"], "[图 keep:" + copied["id"] + "]")
        for said in (done["said"], copied["said"], refused["said"], sent["能对外说"], listed["能对外说"]):
            self.assertNotRegex(said, r"收藏夹|本聊天资料|审查|keep|/|\.png|MB")

    async def test_gate_rejects_wrong_type_virus_unclear_verdict_and_bad_paths(self):
        for setup, expect in ((lambda: setattr(self, "mime", "application/x-executable"), "真实格式"),
                              (lambda: setattr(self, "clam", 1), "杀毒报警"),
                              (lambda: setattr(self, "verdict", "我觉得还行"), "没给出明确结论")):
            self.mime, self.clam, self.verdict = "image/png", 0, '{"verdict": "pass", "reason": "ok"}'
            setup()
            result = await self.save(area="chat", source="m3", path="a.png")
            self.assertFalse(result["saved"])
            self.assertIn(expect, result["reason"])
        self.mime, self.clam, self.verdict = "image/jpeg", 0, '{"verdict": "pass", "reason": "ok"}'
        self.assertIn("后缀要用 .jpg 或 .jpeg", (await self.save(area="chat", source="m3", path="猜错了.png"))["reason"])
        for path in ("../a.png", ".hidden.png", "a/b/c/d.png", ""):
            self.assertIn("存放路径", (await self.save(area="chat", source="m3", path=path))["reason"])
        self.assertEqual([p for p in (self.root / "archive").rglob("*") if p.is_file()], [])

    async def test_quota_duplicate_move_delete_and_shadow(self):
        first = await self.save(area="chat", source="m3", path="a.png")
        self.assertIn("已经有文件", (await self.save(area="chat", source="m3", path="a.png"))["reason"])
        with patch.dict(storage.LIMITS, chat=len(png()) + 1):
            self.assertIn("满了", (await self.save(area="chat", source="m3", path="b.png"))["reason"])
        self.assertIn("后缀", await self.tool.call(self.chat, "move", id=first["id"], path="b.gif"))
        self.assertIn("改好了，现在叫「b」", await self.tool.call(self.chat, "move", id=first["id"], path="收藏/b.png"))
        base = self.root / "archive/chats" / storage.chat_key(self.chat)
        self.assertTrue((base / "收藏/b.png").exists())
        self.assertIn("没有", await self.tool.call(self.other, "delete", id=first["id"]))
        self.assertIn("删掉了", await self.tool.call(self.chat, "delete", id=first["id"]))
        self.assertFalse((base / "收藏/b.png").exists())
        self.config["shadow_groups"] = ["1"]
        self.assertIn("影子", await self.tool.call(self.chat, "save", area="chat", source="m3", path="c.png"))

    async def test_sandbox_output_and_drawn_image_go_to_common_after_review(self):
        run_id = "b" * 32
        outputs = sandbox_io.save_outputs(runtime.data_dir / "sandbox_results", self.chat, run_id, [
            {"name": "note.md", "data": base64.b64encode("# 今天的新闻\n内容".encode()).decode()},
            {"name": "anim.gif", "data": base64.b64encode(gif()).decode()}])
        self.assertEqual([o["ref"] for o in outputs], [f"sandbox:{run_id}_0", f"sandbox:{run_id}_1"])
        self.assertIn("media", outputs[1])
        self.mime = "text/plain"
        done = await self.save(area="common", source=outputs[0]["ref"], path="news/今天.md")
        self.assertTrue(done["saved"], done)
        self.assertEqual(self.text_review.call_args.args[3], ["main"])      # 没配审查模型就用主模型
        self.config["sandbox"]["review_provider_ids"] = ["review"]
        self.mime = "image/png"
        self.assertTrue((await self.save(area="common", source="draw:x1", path="自己画的/x1.png"))["saved"])
        self.assertEqual(self.text_review.call_count, 1)                    # 图片走识图审查
        self.assertEqual(self.image_review.call_args.args[3], ["review"])
        self.assertIn("不属于当前聊天", (await self.save(self.other, area="common", source=outputs[0]["ref"], path="n.md"))["reason"])
        self.mime = "text/plain"
        self.assertTrue((await self.save(area="common", source=outputs[0]["ref"], path="news/再存一份.md"))["saved"])
        self.assertEqual(self.text_review.call_args.args[3], ["review"])
        self.assertIn("UTF-8", (await self.save(area="common", source="draw:x1", path="坏.txt"))["reason"])


    async def test_chat_copies_full_disk_path_conflicts_and_huge_images_are_refused(self):
        # 审查发现：聊天图片经沙箱原样转存能绕过「聊天来的要多审」；磁盘满和路径冲突会抛原始错误、留下半截文件。
        cached = self.root / "data/images" / (storage.hashlib.sha256(png()).hexdigest()[:20] + ".png")
        cached.write_bytes(png())
        out = sandbox_io.save_outputs(runtime.data_dir / "sandbox_results", self.chat, "d" * 32, [
            {"name": "copy.png", "data": base64.b64encode(png()).decode()}])
        copied = await self.save(area="common", source=out[0]["ref"], path="转存.png")
        self.assertTrue(copied["saved"], copied)
        self.assertIn("适不适合公用", self.image_review.call_args.args[0])          # 原样转存也认得出是聊天来的
        self.config["shadow"] = False
        friend = "napcat:FriendMessage:9"
        mine = sandbox_io.save_outputs(runtime.data_dir / "sandbox_results", friend, "e" * 32, [
            {"name": "copy.png", "data": base64.b64encode(png()).decode()}])
        self.assertIn("私聊", (await self.save(friend, area="common", source=mine[0]["ref"], path="偷渡.png"))["reason"])
        cached.unlink()
        self.assertTrue((await self.save(area="chat", source="m3", path="群友的.png"))["saved"])
        self.assertIn("写不进存档区", (await self.save(area="chat", source="m3", path="群友的.png/b.png"))["reason"])
        with patch.object(storage.shutil, "disk_usage", return_value=NS(free=0)):
            self.assertIn("满了", (await self.save(area="chat", source="m3", path="c.png"))["reason"])
        huge = io.BytesIO()
        Image.new("1", (7000, 6000)).save(huge, "PNG")
        self.tool.draw = NS(file=lambda chat, ident: (self.root / "huge.png").write_bytes(huge.getvalue()) and self.root / "huge.png")
        self.assertIn("4000 万像素", (await self.save(area="common", source="draw:x", path="大图.png"))["reason"])
        self.assertEqual([p.name for p in (self.root / "archive").rglob("*.part")], [])
        self.assertEqual(self.listed(self.chat, "chat")["共几个"], 1)


class OutputTests(unittest.TestCase):
    def test_animated_gif_text_and_six_files_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            apng = io.BytesIO()
            frames = [Image.new("RGB", (8, 8), c) for c in ((0, 0, 0), (255, 255, 255))]
            frames[0].save(apng, "PNG", save_all=True, append_images=frames[1:])
            items = [{"name": f"p{i}.png", "data": base64.b64encode(png()).decode()} for i in range(5)]
            items[1] = {"name": "move.png", "data": base64.b64encode(apng.getvalue()).decode()}
            items += [{"name": "a.gif", "data": base64.b64encode(gif()).decode()},
                      {"name": "late.py", "data": base64.b64encode(b"print(1)").decode()}]
            saved = sandbox_io.save_outputs(Path(temp), "c", "c" * 32, items)
        self.assertEqual(len(saved), 6)                                   # 第 7 个不收
        self.assertIn("error", saved[1])                                  # 只有 GIF 可以多帧
        self.assertIn("media", saved[5])


if __name__ == "__main__":
    unittest.main()
