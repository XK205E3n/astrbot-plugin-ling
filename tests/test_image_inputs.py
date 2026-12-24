"""图片来源离线测试：真实本地 PNG、file URI、假 HTTP 与识图，不联网。"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from PIL import Image, ImageDraw

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "plugins"))
from ling_core import images  # noqa: E402
from ling_core.transcript import Msg, Transcript  # noqa: E402

CHAT = "napcat:GroupMessage:test"


class ImageInputTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = Transcript(self.root / "transcript.db")
        self.addCleanup(self.log.db.close)
        self.http = MagicMock()
        self.http.get.side_effect = AssertionError("unexpected HTTP request")
        self.http.__aenter__.return_value = self.http
        for p in (patch.object(images, "runtime", NS(data_dir=self.root, transcript=self.log)),
                  patch.object(images.aiohttp, "ClientSession", return_value=self.http),
                  patch.object(images, "look", AsyncMock(return_value="一只猫"))):
            p.start()
            self.addCleanup(p.stop)

    def source(self, name="猫 #1%.png", color="red"):
        path = self.root / name
        Image.new("RGB", (16, 12), color).save(path)
        return path

    async def test_caption_failure_keeps_cached_original_and_later_image(self):
        first, last = self.source(), self.source("last.png", "blue")
        for failure in (OSError("tile failed"), ""):
            images.look.side_effect = [failure, "第二张"]
            text, paths = await images._store_content("[图片][图片]", [str(first), str(last)], CHAT)
            self.assertIn("图片未读取", text)
            self.assertTrue(text.endswith("[图片：第二张]"))
            self.assertEqual([Path(p).read_bytes() for p in paths], [first.read_bytes(), last.read_bytes()])

    def response(self, data, error=None):
        response = MagicMock()
        response.__aenter__.return_value = response
        response.raise_for_status.side_effect = error
        response.read = AsyncMock(return_value=data)
        return response

    async def test_local_path_and_encoded_file_uris(self):
        src = self.source()
        refs = [str(src), src.as_uri(), src.as_uri().replace("file:///", "file://localhost/")]
        text, paths = await images._store_content("前[图片]中[图片]后[图片]尾", refs, CHAT)
        self.assertEqual(text, "前[图片：一只猫]中[图片：一只猫]后[图片：一只猫]尾")
        self.assertEqual(len(paths), 3)
        for path in paths:
            self.assertEqual(Path(path).parent, self.root / "images")
            self.assertEqual(Path(path).read_bytes(), src.read_bytes())
        self.http.get.assert_not_called()
        self.assertEqual(images.look.await_count, 1)  # 同一图片的路径/URI重复出现，识图结果复用。

    async def test_http_and_https_check_status_before_reading(self):
        data = self.source().read_bytes()
        responses = [self.response(data), self.response(data)]
        self.http.get.side_effect = responses
        refs = ["http://images.test/one", "https://images.test/two"]
        text, paths = await images._store_content("[图片][图片]", refs, CHAT)
        self.assertEqual(text, "[图片：一只猫][图片：一只猫]")
        self.assertEqual([Path(p).read_bytes() for p in paths], [data, data])
        self.assertEqual([c.args[0] for c in self.http.get.call_args_list], refs)
        for response in responses:
            self.assertEqual([c[0] for c in response.mock_calls][:3],
                             ["__aenter__", "raise_for_status", "read"])

    async def test_one_missing_image_keeps_survivors_and_original_positions(self):
        first, last = self.source("first.png"), self.source("last.png", "blue")
        images.look.side_effect = ["第一张", "第三张"]
        refs = [str(first), str(self.root / "missing.png"), str(last)]
        text, paths = await images._store_content("甲[图片]乙[图片]丙[图片]丁", refs, CHAT)
        self.assertEqual(text, "甲[图片：第一张]乙[图片未读取]丙[图片：第三张]丁")
        self.assertEqual(paths[1], "")
        self.assertEqual([Path(p).read_bytes() if p else None for p in paths],
                         [first.read_bytes(), None, last.read_bytes()])
        self.assertEqual(images.look.await_count, 2)

    async def test_http_errors_and_non_images_keep_text_and_later_image(self):
        good = self.source()
        error = images.aiohttp.ClientResponseError(Mock(), (), status=403)
        forbidden = self.response(good.read_bytes(), error)
        self.http.get.side_effect = [forbidden, self.response(b"<html>not an image</html>")]
        refs = ["https://images.test/expired", "https://images.test/html", str(good)]
        text, paths = await images._store_content("正文[图片]和[图片]及[图片]结尾", refs, CHAT)
        self.assertEqual(text, "正文[图片未读取]和[图片未读取]及[图片：一只猫]结尾")
        self.assertEqual(paths[:2], ["", ""])
        self.assertEqual(Path(paths[2]).read_bytes(), good.read_bytes())
        forbidden.read.assert_not_awaited()
        images.look.assert_awaited_once()

    async def test_direct_and_forward_stay_separate_and_persist(self):
        direct, forward = self.source("direct.png"), self.source("forward.png", "blue")
        images.look.side_effect = ["直接图", "历史图"]
        message = Msg(CHAT, "1", 1, "sender", "群友", "本人文字[图片]失败[图片]",
                      images=[str(direct), str(self.root / "missing.png")],
                      forward_text="原作者：转发文字[图片]", forward_images=[forward.as_uri()])
        self.log.add(message)
        await images.store(message)
        self.assertEqual(message.text, "本人文字[图片：直接图]失败[图片未读取]")
        self.assertEqual(message.forward_text, "原作者：转发文字[图片：历史图]")
        self.assertEqual(Path(message.images[0]).read_bytes(), direct.read_bytes())
        self.assertEqual(message.images[1], "")
        self.assertEqual([Path(p).read_bytes() for p in message.forward_images], [forward.read_bytes()])
        self.log.cache.clear()
        stored = self.log.find(CHAT, "1")
        self.assertEqual(stored, message)

    async def test_meme_tag_is_metadata_and_mixed_images_remain_eligible(self):
        first,second=self.source("a.png"),self.source("b.png","blue")
        for i,(captions,expected,flags) in enumerate([
            (["【梗图】鼓掌猫","【梗图】贴字猫"],True,[]),
            (["【梗图】鼓掌猫","真实公告"],False,[]),
            (["普通描述","普通描述"],True,[0,1])]):
            images.look.side_effect=captions
            m=Msg(CHAT,str(i),i,"u","甲","[图片][图片]",images=[str(first),str(second)],spoken_text="")
            self.log.add(m)
            await images.store(m,flags)
            self.assertEqual(m.meme_image,expected)
            self.assertNotIn("【梗图】",m.text)
            self.log.cache.clear()
            self.assertEqual(self.log.find(CHAT,str(i)).meme_image,expected)

    async def test_visual_interest_tag_from_direct_image_only(self):
        src=str(self.source())
        for i,(caption,expected) in enumerate([("【兴趣梗图】机器人拣错了东西",True),
                                               ("【梗图】八卦截图",False),("【普通图】公交时间表",False)]):
            self.log.add(m:=Msg(CHAT,str(i),i,"u","群友","[图片]",images=[src],spoken_text=""))
            images.look.return_value=caption
            await images.store(m)
            self.assertEqual(m.meme_interest,expected)
            self.assertNotIn("【兴趣梗图】",m.text)
            self.assertNotIn("【普通图】",m.text)
            self.log.cache.clear()
            self.assertEqual(self.log.find(CHAT,str(i)).meme_interest,expected)
        self.log.add(m:=Msg(CHAT,"mixed",4,"u","群友","[图片]",images=[src],forward_text="[图片]",forward_images=[src]))
        images.look.side_effect=["【梗图】趣闻","【兴趣梗图】历史转发"]
        await images.store(m)
        self.assertFalse(m.meme_interest)

    async def test_empty_caption_preserves_image_and_text(self):
        images.look.return_value = ""
        text, paths = await images._store_content("正文[图片]结尾", [str(self.source())], CHAT)
        self.assertEqual(text, "正文[图片未读取：原图已保存，描述未取得]结尾")
        self.assertEqual(len(paths), 1)

    def test_actual_host_preprocessing_produces_readable_local_reference(self):
        source = self.source()
        # 独立进程避开其他离线测试的宿主 stub；只调用预处理方法，不启动宿主。
        script = '''
import asyncio, sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
sys.path.insert(0, sys.argv[2])
from astrbot.core.message.components import Image
from astrbot.core.pipeline.preprocess_stage.stage import PreProcessStage
from ling_core import images
from ling_core.transcript import Msg

async def check():
    src = Path(sys.argv[1])
    component = Image(file=src.as_uri())
    event = NS(track_temporary_local_file=Mock(), untrack_temporary_local_file=Mock())
    await PreProcessStage()._normalize_image_component(event, component)
    assert component.url == component.file == component.path == str(src)
    runtime = NS(data_dir=src.parent, transcript=NS(save=Mock()))
    with patch.object(images, "runtime", runtime), patch.object(images, "look", AsyncMock(return_value="宿主图")), \\
         patch.object(images.aiohttp, "ClientSession") as client:
        client.return_value.__aenter__.return_value.get.side_effect = AssertionError("unexpected HTTP")
        msg = Msg("test", "1", 1, "user", "群友", "看图[图片]", images=[component.url or component.file])
        await images.store(msg)
        assert msg.text == "看图[图片：宿主图]"
        assert Path(msg.images[0]).read_bytes() == src.read_bytes()
asyncio.run(check())
'''
        result = subprocess.run([sys.executable, "-c", script, str(source), str(REPO / "plugins")],
                                cwd=REPO, capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class ImagePieceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def source(self, size):
        image = Image.new("RGB", size, "white")
        draw = ImageDraw.Draw(image)
        for y in range(0, size[1], 240):
            for x in range(0, size[0], 240):
                draw.rectangle((x, y, x + 239, y + 239), fill=(180, 210, 240) if (x + y) // 240 % 2 else (240, 210, 180))
                draw.text((x + 10, y + 10), f"SEASON 1 ({x},{y})", fill="black")
        path = self.root / "source.png"
        image.save(path)
        return path, image




    def test_tall_chat_retains_six_ordered_tiles_and_extreme_height_is_bounded(self):
        for size, expected in (((960, 6428), 6), ((100, 12000), images.MAX_TILES)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "chat.png"
                Image.new("RGB", size, "white").save(path)
                info = images.image_inputs(str(path))
                self.assertEqual(info["layout"], "vertical")
                self.assertEqual(len(info["parts"]), expected)

    def test_static_single_and_gif_sampled_without_modifying_original(self):
        path, _ = self.source((1600, 900))
        self.assertEqual(images.image_inputs(str(path))["layout"], "single")
        animated = self.root / "animated.gif"
        frames = [Image.new("RGB", (2048, 1200), color) for color in ("red", "blue")]
        frames[0].save(animated, save_all=True, append_images=frames[1:])
        original = animated.read_bytes()
        info = images.image_inputs(str(animated))
        self.assertEqual(info["frame_numbers"], [1, 2])
        self.assertEqual(info["layout"], "animation")
        self.assertTrue(all(p.startswith("data:image/jpeg;base64,") for p in info["parts"]))
        self.assertEqual(animated.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
