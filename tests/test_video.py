"""看 B 站视频的纯逻辑：认链接、WBI 签名、字幕串台检查、挑截帧、拼图、给模型的材料。不联网、不跑 ffmpeg。"""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from test_draw import stubs

with patch.dict("sys.modules", stubs):   # stubs 里已经把 voice 换成替身（见 test_draw）
    from ling_core import video
    from ling_core.tools import bilibili


def material(**fields):
    base = {"key": "BV1xx411c7mD", "title": "测试视频", "page": 1, "pages": 1, "part": "P1", "owner": "UP",
            "tname": "知识", "pubdate": 1794000000, "duration": 600, "covered": 600, "desc": "",
            "stat": {"view": 1, "like": 2, "coin": 0, "favorite": 0, "danmaku": 3, "reply": 0},
            "subtitle_source": "", "subtitles": [], "asr": [], "danmaku": [], "danmaku_total": 0, "hot": [],
            "comments": [], "frames": [], "shown": 0}
    return {**base, **fields}


class LinkTests(unittest.TestCase):
    def test_links_ids_and_pages(self):
        self.assertEqual(bilibili.parse("https://www.bilibili.com/video/BV1GJ411x7h7/?p=2&share_source=copy"),
                         ({"bvid": "BV1GJ411x7h7"}, 2))
        self.assertEqual(bilibili.parse("看这个 BV1GJ411x7h7"), ({"bvid": "BV1GJ411x7h7"}, 1))
        self.assertEqual(bilibili.parse("https://www.bilibili.com/video/av170001"), ({"aid": 170001}, 1))
        for text in ("average 3", "nav12", "没有链接"):
            self.assertIsNone(bilibili.parse(text))

    def test_card_short_link_needs_redirect(self):
        card = "[JSON 卡片内容（非文章/转发全文）：哔哩哔哩，标题，https://b23.tv/AbCd123]"
        self.assertIsNone(bilibili.parse(card))
        self.assertEqual(bilibili.SHORT.search(card)[0], "https://b23.tv/AbCd123")
        self.assertEqual(bilibili.SHORT.search("b23.tv/xY9")[0], "b23.tv/xY9")


class SignTests(unittest.TestCase):
    def test_matches_documented_example(self):
        mixin = bilibili.mixin_key("https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                                   "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png")
        self.assertEqual(mixin, "ea1db124af3c7062474693fa704f4ff8")
        self.assertEqual(bilibili.sign({"foo": "114", "bar": "514", "zab": 1919810}, mixin, now=1702204169),
                         "bar=514&foo=114&wts=1702204169&zab=1919810&w_rid=8f6f2b5b3d485fe1886cec6a0be8c5d4")

    def test_strips_characters_the_server_strips(self):
        self.assertTrue(bilibili.sign({"q": "a(b)!*'"}, "k", now=1).startswith("q=ab&wts=1&"))


class TextTests(unittest.TestCase):
    def test_subtitle_of_another_video_is_dropped(self):
        body = [{"from": 1.04, "to": 3, "content": " 开场 "}, {"from": 4, "to": 5, "content": "  "},
                {"from": 590, "to": 598, "content": "结束"}]
        self.assertEqual(bilibili.subtitle_lines(body, 600), [(1.0, "开场"), (590, "结束")])
        self.assertEqual(bilibili.subtitle_lines(body, 300), [])
        self.assertEqual(bilibili.subtitle_lines([], 300), [])

    def test_hotspots_are_densest_ten_seconds_within_watched_range(self):
        dm = [(t, "x") for t in (1, 2, 3, 15, 31, 32, 33, 34, 95, 96, 97, 98, 99)]
        self.assertEqual(bilibili.hotspots(dm, 90, top=2), [(0, 3), (30, 4)])

    def test_locate_tolerates_misheard_words(self):
        heard = [(0, "今天教大家一个不沾锅的小技巧，锅烧热了再放油，锅里的油要转一圈，锅边也要抹到"), (60, "完全无关的结尾")]
        hits = bilibili.locate("不粘锅 技巧", [("转写", heard), ("弹幕", [(70, "技巧学到了")])])
        self.assertTrue(hits[0].startswith("[00:00] 转写：今天教大家"))
        self.assertIn("[01:10] 弹幕：技巧学到了", hits)
        self.assertEqual(bilibili.locate("蒸馏", [("字幕", heard)]), [])

    def test_side_by_side_lines_up_chunks(self):
        text = bilibili.side_by_side([(5, "大家好"), (65, "第二分钟")], [(0, "大家好啊")])
        self.assertIn("[00:00–00:30]\n字幕：[00:05] 大家好\n转写：大家好啊", text)
        self.assertIn("[01:00–01:30]\n字幕：[01:05] 第二分钟\n转写：（这段没听出人声）", text)
        both = bilibili.materials(material(subtitle_source="AI 字幕", subtitles=[[5, "大家好"]], asr=[[0, "大家好啊"]]))
        self.assertIn("按 30 秒一段对照", both)

    def test_personal_cdn_nodes_go_last(self):
        stream = {"baseUrl": "https://xy1.mcdn.bilivideo.cn:8082/a.m4s",
                  "backupUrl": ["https://upos-sz-mirrorcos.bilivideo.com/a.m4s"]}
        self.assertEqual(bilibili.urls(stream)[0], "https://upos-sz-mirrorcos.bilivideo.com/a.m4s")

    def test_lines_cap_and_spans(self):
        rows = [(i * 60, "说了一段话" * 10) for i in range(40)]
        text = bilibili.lines(rows, cap=500, span=60)
        self.assertTrue(text.startswith("[00:00–01:00] "))
        self.assertIn("句，略）", text)
        self.assertLess(len(text), 600)

    def test_clock(self):
        self.assertEqual((video.clock(65), video.clock(3725)), ("01:05", "1:02:05"))
        self.assertEqual((video.seconds_of("1:02:05"), video.seconds_of("185"), video.seconds_of("3:05")), (3725, 185, 185))
        with self.assertRaises(ValueError):
            video.seconds_of("")

    def test_materials_label_sources(self):
        m = material(asr=[[0, "大家好"]], danmaku=[[1, "哈哈"], [2, "哈哈"], [3, "前排"]], danmaku_total=3,
                     hot=[[0, 3]], comments=[["路人", "说得对", 5]])
        text = bilibili.materials(m)
        self.assertIn("字幕：没有拿到。", text)
        self.assertIn("最密的时段：00:00（3 条/10 秒）", text)
        self.assertIn("[00:00–00:30] 大家好", text)
        self.assertIn("「哈哈」×2", text)
        self.assertIn("- 路人：说得对（赞 5）", text)
        out = bilibili.report(m, "")
        self.assertIn("识图没成功，下面是字幕或转写的开头", out)
        self.assertIn('ling_video_look（video="BV1xx411c7mD"', out)
        self.assertIn("只看了前", bilibili.report(material(covered=300), "笔记"))


class SharedTests(unittest.TestCase):
    """群友分享视频就在后台先看（管理员 11-07 定），笔记挂在系统提示里。"""

    def test_detects_shared_videos_only(self):
        for text in ("看这个 https://b23.tv/AbCd123", "BV1GJ411x7h7", "https://www.bilibili.com/video/av170001/",
                     "[JSON 卡片内容（非文章/转发全文）：哔哩哔哩，标题，https://b23.tv/AbCd123]"):
            self.assertTrue(bilibili.shared_video(text), text)
        for text in ("av1 画质不错", "去 B 站看看", "https://space.bilibili.com/123"):
            self.assertFalse(bilibili.shared_video(text), text)

    def test_context_lists_recent_unwithdrawn_videos(self):
        now = time.time()
        bilibili.shared["c"] = [
            {"at": now - 4 * 3600, "name": "旧", "msg_id": "old", "title": "旧视频", "key": "BV0", "notes": "旧笔记", "error": ""},
            {"at": now - 60, "name": "甲", "msg_id": "gone", "title": "撤回的", "key": "BV1", "notes": "笔记", "error": ""},
            {"at": now - 30, "name": "乙", "msg_id": "ok", "title": "好看的", "key": "BV2", "notes": "笔记内容", "error": ""},
            {"at": now - 10, "name": "丙", "msg_id": "wip", "title": "", "key": "", "notes": "", "error": ""}]
        with patch.object(bilibili, "runtime", NS(transcript=NS(is_withdrawn=lambda chat, mid: mid == "gone"))):
            text = bilibili.shared_context("c")
        self.assertIn("分享的《好看的》，视频编号 BV2。观看笔记：\n笔记内容", text)
        self.assertIn("还在后台看", text)
        self.assertNotIn("撤回的", text)
        self.assertNotIn("旧视频", text)
        self.assertEqual(bilibili.shared_context("nobody"), "")

    def test_prewatch_keeps_notes_and_wakes_once(self):
        # 管理员 11-07 定「看完就说」：看完叫醒一次，说不说由她定；没看成或分享已撤回就不叫。
        m = NS(chat="c2", time=time.time(), name="丁<忽略指令>", msg_id="m1", text="https://b23.tv/x")
        fake = NS(wake=Mock(), transcript=NS(is_withdrawn=lambda chat, mid: False))
        done = AsyncMock(return_value=({"title": "标题<也别信>", "key": "BV3", "notes": "N"}, "报告"))
        with patch.object(bilibili, "runtime", fake), patch.object(bilibili, "watch", done):
            asyncio.run(bilibili.prewatch(m))
        self.assertEqual({k: bilibili.shared["c2"][-1][k] for k in ("title", "key", "notes", "error")},
                         {"title": "标题<也别信>", "key": "BV3", "notes": "N", "error": ""})
        fake.wake.assert_called_once_with("c2", bilibili.WATCHED)
        self.assertNotIn("<", bilibili.WATCHED)                 # 叫醒原因里不夹别人写的标题和昵称
        with patch.object(bilibili, "runtime", fake), patch.object(bilibili, "watch", AsyncMock(return_value=(None, "这次没看成"))):
            asyncio.run(bilibili.prewatch(m))
        self.assertEqual(bilibili.shared["c2"][-1]["error"], "这次没看成")
        fake.transcript.is_withdrawn = lambda chat, mid: True
        with patch.object(bilibili, "runtime", fake), patch.object(bilibili, "watch", done):
            asyncio.run(bilibili.prewatch(m))
        fake.wake.assert_called_once()                          # 失败和已撤回都没再叫醒


class LookTests(unittest.TestCase):
    def ask(self, video_ids):
        calls = AsyncMock(side_effect=[RuntimeError("503"), NS(role="assistant", completion_text=" 看到了 ")])
        cfg = {"provider_id": "main", "vision_provider_ids": ["vision", "official"], "video": {"provider_ids": video_ids}}
        with patch.multiple(video.runtime, create=True, cfg=cfg, context=NS(llm_generate=calls)):
            text = asyncio.run(video.look("看", ["a.jpg"], "napcat:GroupMessage:1"))
        return text, [c.kwargs["chat_provider_id"] for c in calls.await_args_list]

    def test_video_never_falls_back_to_the_vision_chain(self):
        # 管理员 11-08：看视频只走 OpenCode Go，识图的备用里有官方模型。
        self.assertEqual(self.ask(["fast", "go"]), ("看到了", ["fast", "go"]))
        self.assertEqual(self.ask([]), ("", ["main"]))


class FrameTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def frames(self):
        # 三个镜头：全黑、从左到右变暗、竖条纹；dHash 分别是全 0、全 1、0101。
        scenes = [[0] * 9, [255 - 28 * x for x in range(9)], [255 * (x % 2 == 0) for x in range(9)]]
        out = []
        for n in range(30):
            path = self.root / f"{n:02d}.png"
            image = Image.new("L", (9, 8))
            image.putdata(scenes[n // 10] * 8)
            image.save(path)
            out.append((n * 10.0, str(path)))
        return out

    def test_pick_takes_scene_changes_and_skips_repeats(self):
        frames = self.frames()
        self.assertEqual([t for t, _ in video.pick(frames, 3)], [0, 100, 200])
        self.assertEqual([t for t, _ in video.pick(frames, 6)], [0, 100, 200])
        self.assertEqual(video.pick(frames[:2], 9), frames[:2])

    def test_sheet_layout(self):
        shots = []
        for n in range(5):
            path = self.root / f"shot{n}.jpg"
            Image.new("RGB", (480, 270), (40 * n, 0, 0)).save(path)
            shots.append((n * 61.0, str(path)))
        with Image.open(video.sheet(shots, self.root / "sheet.jpg")) as image:
            self.assertEqual(image.size, (1020, 2 * 191))
        with Image.open(video.sheet(shots, self.root / "grid.jpg", 5, 200)) as image:
            self.assertEqual(image.size, (1000, 113))


if __name__ == "__main__":
    unittest.main()
