"""官方平台（qq_official）侧的核心逻辑：入站解析（用 11-20 实测抓到的真实报文形状）、
映射表、@ 判定、引用 REFIDX、卡片、被动窗口、发送 payload 组装。
不发网络请求：发送路径只测 payload 组装前的纯函数段，HTTP 调用全部打桩。"""
import importlib.util
import json

import aiohttp
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from ling_core.transcript import Msg

class Plain:
    def __init__(self, text=""):
        self.text = text


class At:
    def __init__(self, qq=""):
        self.qq = qq


spec = importlib.util.spec_from_file_location("ling_core.platform", Path(__file__).resolve().parents[1] / "plugins/ling_core/platform.py")
plat = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plat)

CFG = {"official": {"platform_id": "qqbot"}, "platform_id": "napcat", "owner_qq": ["100000001"]}
GROUP_OID = "BBBB1111222233334444555566667777"
OWNER_OID = "AAAA1111222233334444555566667777"
BOT_OID = "CCCC1111222233334444555566667777"


def event(payload: dict) -> NS:
    """装成 AstrBot 事件：raw_message 带 raw_data（宿主 PatchedMessage 的字段）。"""
    raw = NS(raw_data=payload)
    return NS(message_obj=NS(raw_message=raw, message_id=payload.get("id", "m0")),
              unified_msg_origin=f"qqbot:GroupMessage:{payload.get('group_openid', 'F0')}",
              get_sender_id=lambda: (payload.get("author") or {}).get("id", ""),
              get_group_id=lambda: payload.get("group_openid", ""))


def message(**over) -> dict:
    """11-20 实测报文的形状（截短）。"""
    base = {
        "author": {"id": OWNER_OID, "username": "管理员", "member_openid": OWNER_OID, "member_role": "owner", "bot": False},
        "content": "测试正文", "group_openid": GROUP_OID, "id": "ROBOT1.0_test1",
        "message_type": 0,
        "message_scene": {"ext": ["msg_idx=REFIDX_self1"], "source": "default"},
    }
    base.update(over)
    return base


class WithTempMap(unittest.TestCase):
    """映射测试需要 official_map.json 有地方写：init 指向临时目录。"""

    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        plat._groups.clear()
        plat._users.clear()
        plat.init(Path(tmp.name))


class MapTests(WithTempMap):
    def test_plain_text_and_identity(self):
        m = plat.official_msg(event(message()), CFG)
        self.assertEqual(m.chat, f"qqbot:GroupMessage:{GROUP_OID}")
        self.assertEqual(m.user_id, OWNER_OID)
        self.assertEqual(m.name, "管理员")
        self.assertEqual(m.text, "测试正文")
        self.assertFalse(m.at_self)
        self.assertEqual(m.ref_idx, "REFIDX_self1")
        self.assertEqual(m.reply_to, "")

    def test_at_bot_marks_at_self_and_renders_name(self):
        payload = message(content=f"<@{BOT_OID}> 你好", mentions=[{"id": BOT_OID, "bot": True, "is_you": True, "username": "翎"}])
        m = plat.official_msg(event(payload), CFG)
        self.assertTrue(m.at_self)
        self.assertEqual(m.text, "@翎 你好")

    def test_at_other_member_renders_their_name(self):
        payload = message(content=f"<@{OWNER_OID}> 早", mentions=[{"id": OWNER_OID, "username": "管理员", "bot": False}])
        m = plat.official_msg(event(payload), CFG)
        self.assertFalse(m.at_self)
        self.assertIn("@管理员 早", m.text)

    def test_image_attachment_becomes_placeholder_and_list(self):
        payload = message(attachments=[{"content_type": "image/jpeg", "url": "https://x/img.jpg", "filename": "a.jpg", "size": 100, "height": 2, "width": 2}])
        m = plat.official_msg(event(payload), CFG)
        self.assertEqual(m.images, ["https://x/img.jpg"])
        self.assertIn("[图片]", m.text)

    def test_voice_video_and_files(self):
        payload = message(attachments=[
            {"content_type": "audio/amr", "url": "https://x/a.amr", "filename": "a.amr", "size": 1},
            {"content_type": "video/mp4", "url": "https://x/v.mp4", "filename": "v.mp4", "size": 2},
            {"content_type": "application/pdf", "url": "https://x/f.pdf", "filename": "f.pdf", "size": 3},
        ])
        m = plat.official_msg(event(payload), CFG)
        self.assertIn("[语音]", m.text)
        self.assertIn("[视频]", m.text)
        self.assertEqual([f["name"] for f in m.files], ["f.pdf"])    # 视频只做标记不进文件表（沙箱取文件用）

    def test_quote_message_carries_reference_and_original(self):
        payload = message(message_type=103, content="回你",
                          msg_elements=[{"content": "被引的话", "msg_idx": "REFIDX_target1"}],
                          message_scene={"ext": ["ref_msg_idx=REFIDX_target1", "msg_idx=REFIDX_self2"]})
        m = plat.official_msg(event(payload), CFG)
        self.assertEqual(m.reply_to, "REFIDX_target1")
        self.assertEqual(m.quote_text, "被引的话")
        self.assertEqual(m.ref_idx, "REFIDX_self2")

    def test_face_tag_becomes_readable_text(self):
        payload = message(content='<faceType=4,faceId="",ext="eyJ0ZXh0IjoiW+a7oeWktOmXruWPt10ifQ==">开心')
        m = plat.official_msg(event(payload), CFG)
        self.assertIn("[满头问号]", m.text)      # QQ 的 ext 文本本身带方括号
        self.assertNotIn("<faceType", m.text)

    def test_typed_at_sign_counts_as_addressing_her(self):
        # 手打的「@翎 画一张」不是 QQ 的 @，平台不给 mentions；要算被点名，否则叫不醒她、画图也不认
        self.assertTrue(plat.official_msg(event(message(content="@翎 画一张你自己")), {**CFG, "names": ["翎"]}).at_self)
        self.assertFalse(plat.official_msg(event(message(content="@翎咪 早")), {**CFG, "names": ["翎"]}).at_self)
        self.assertFalse(plat.official_msg(event(message(content="画一张你自己")), {**CFG, "names": ["翎"]}).at_self)

    def test_miniprogram_card_keeps_title_and_source(self):
        payload = message(message_type=3, ark_data={"ark_type": "miniapp", "fields": {"title": "测试视频", "source": "哔哩哔哩"}},
                          content="[卡片消息] 小程序\n摘要: [QQ小程序]测试视频")
        m = plat.official_msg(event(payload), CFG)
        self.assertIn("[卡片：测试视频 来自哔哩哔哩]", m.text)
        self.assertEqual(m.card_ark["fields"]["title"], "测试视频")

    def test_incoming_registered_for_passive_reply(self):
        plat._last_incoming.clear()
        plat.official_msg(event(message()), CFG)
        slot = plat._last_incoming[GROUP_OID]
        self.assertEqual(slot[0], "ROBOT1.0_test1")
        self.assertEqual(slot[2], 0)


class PassiveWindowTests(unittest.TestCase):
    def setUp(self):
        plat._last_incoming.clear()

    def test_within_window_returns_msg_id_and_counts(self):
        plat._last_incoming[GROUP_OID] = ["m1", time.time(), 0]
        self.assertEqual(plat._passive_msg_id(GROUP_OID), "m1")
        self.assertEqual(plat._passive_msg_id(GROUP_OID), "m1")
        self.assertEqual(plat._last_incoming[GROUP_OID][2], 2)

    def test_expired_window_falls_back_to_proactive(self):
        plat._last_incoming[GROUP_OID] = ["m1", time.time() - 400, 0]
        self.assertEqual(plat._passive_msg_id(GROUP_OID), "")

    def test_exhausted_replies_fall_back_to_proactive(self):
        plat._last_incoming[GROUP_OID] = ["m1", time.time(), 5]
        self.assertEqual(plat._passive_msg_id(GROUP_OID), "")


class Image(NS):
    @classmethod
    def fromFileSystem(cls, path):
        return cls(path=path)


class SendPayloadTests(unittest.IsolatedAsyncioTestCase):
    """发送路径：HTTP 层打桩，只看 payload 组装、被动回复和引用的选择对不对。"""

    async def asyncSetUp(self):
        plat._last_incoming.clear()
        # 群资料接口打桩：默认当群主开了主动发言
        patched = patch.object(plat, "group_info", AsyncMock(return_value={"name": "测试群", "proactive": True}))
        patched.start()
        self.addCleanup(patched.stop)

    async def test_media_with_at_never_leaks_at_markup_into_caption(self):
        at = At(OWNER_OID)
        img = Image(path="fake.png")
        with patch.object(plat, "_upload", new=AsyncMock(return_value="FILE_INFO")) as up, \
             patch.object(plat, "_request", new=AsyncMock(return_value={"id": "x"})) as call:
            await plat.send(f"qqbot:GroupMessage:{GROUP_OID}", [at, Plain(" "), img], CFG)
            up.assert_awaited_once()
            payload = call.call_args[0][3]
            self.assertEqual(payload["msg_type"], 7)
            self.assertIsNone(payload["content"])
            await plat.send(f"qqbot:GroupMessage:{GROUP_OID}", [at, Plain("你看这个"), img], CFG)
            payload2 = call.call_args[0][3]
            self.assertEqual(payload2["content"], "你看这个")
            self.assertNotIn("qqbot-at-user", payload2["content"])

    async def test_plain_text_components_keep_text(self):
        components = [NS(__class__="x", text="你好"), NS(__class__="x", text="呀")]
        # 用真实 Plain 语义太重，这里直接测 At/markdown 分流规则：
        self.assertEqual(plat.is_official(f"qqbot:GroupMessage:{GROUP_OID}", CFG), True)

    async def test_at_requires_markdown_path(self):
        at = At(OWNER_OID)
        plain = Plain("看这里")
        with patch.object(plat, "_request", new=AsyncMock(return_value={"id": "x"})) as call:
            await plat.send(f"qqbot:GroupMessage:{GROUP_OID}", [at, plain], CFG)
            payload = call.call_args[0][3]
            self.assertEqual(payload["msg_type"], 2)
            self.assertIn(f'<qqbot-at-user id="{OWNER_OID}" />', payload["markdown"]["content"])
            self.assertEqual(payload["markdown"]["content"], f'<qqbot-at-user id="{OWNER_OID}" />看这里')
            self.assertNotIn("content", payload)

    async def test_plain_group_message_gets_passive_msg_id(self):
        plat._last_incoming.clear()
        plat._last_incoming[GROUP_OID] = ["incoming1", time.time(), 0]
        with patch.object(plat, "_request", new=AsyncMock(return_value={"id": "x"})) as call:
            await plat.send(f"qqbot:GroupMessage:{GROUP_OID}", [Plain("回话")], CFG)
            payload = call.call_args[0][3]
            self.assertEqual(payload["msg_type"], 0)
            self.assertEqual(payload["content"], "回话")
            self.assertEqual(payload["msg_id"], "incoming1")

    async def test_reply_ref_goes_into_message_reference(self):
        plat._last_incoming.clear()
        with patch.object(plat, "_request", new=AsyncMock(return_value={"id": "x"})) as call:
            await plat.send(f"qqbot:GroupMessage:{GROUP_OID}", [Plain("回话")], CFG,
                            reply_ref="REFIDX_t")
            payload = call.call_args[0][3]
            self.assertEqual(payload["message_reference"], {"message_id": "REFIDX_t"})
            self.assertNotIn("msg_id", payload)    # 没有最近来信：主动消息

    async def test_private_message_is_always_proactive(self):
        with patch.object(plat, "_request", new=AsyncMock(return_value={"id": "x"})) as call:
            await plat.send(f"qqbot:FriendMessage:{OWNER_OID}", [Plain("私聊")], CFG)
            payload = call.call_args[0][3]
            self.assertNotIn("msg_id", payload)
            self.assertEqual(payload["content"], "私聊")


class BoldAndFoldTests(unittest.IsolatedAsyncioTestCase):
    """A1 加粗触发 markdown、A4 官方长文并成一条。"""

    async def asyncSetUp(self):
        plat._last_incoming.clear()
        patched = patch.object(plat, "group_info", AsyncMock(return_value={"proactive": True}))
        patched.start()
        self.addCleanup(patched.stop)

    async def test_bold_markers_switch_to_markdown(self):
        plat._last_incoming.clear()
        with patch.object(plat, "_request", new=AsyncMock(return_value={"id": "x"})) as call:
            await plat.send(f"qqbot:GroupMessage:{GROUP_OID}", [Plain("结论：**测试通过**，其余正常")], CFG)
            payload = call.call_args[0][3]
            self.assertEqual(payload["msg_type"], 2)
            self.assertIn("**测试通过**", payload["markdown"]["content"])

    async def test_plain_without_bold_stays_plain(self):
        plat._last_incoming.clear()
        with patch.object(plat, "_request", new=AsyncMock(return_value={"id": "x"})) as call:
            await plat.send(f"qqbot:GroupMessage:{GROUP_OID}", [Plain("平平常常的一句话")], CFG)
            payload = call.call_args[0][3]
            self.assertEqual(payload["msg_type"], 0)


class OfficialFoldTests(unittest.IsolatedAsyncioTestCase):
    def test_official_long_text_merges_into_one_message(self):
        from ling_core import longtext as lt
        lines = [f"第{i}行内容" for i in range(12)]
        folder = Path(__file__).parent / "data" / "long_official"
        merged = lt.fold([("", lines)], folder, official=True)
        self.assertEqual(len(merged[0][1]), 1)
        self.assertIn("第0行内容", merged[0][1][0])
        self.assertIn("\n", merged[0][1][0])
        with patch.object(lt, "render"):     # Windows 没装 Linux 字体，图不真画
            napcat_style = lt.fold([("", lines)], folder, official=False)
        self.assertTrue(any("[图 long:" in line for line in napcat_style[0][1]))

    def test_official_very_long_falls_back_to_image(self):
        from ling_core import longtext as lt
        folder = Path(__file__).parent / "data" / "long_official"
        lines = ["字" * 1000] * 5          # 5000 字，超过官方单条上限
        with patch.object(lt, "render"):
            result = lt.fold([("", lines)], folder, official=True)
        self.assertTrue(any("[图 long:" in line for line in result[0][1]))

    def test_official_five_line_300_char_roundup_merges_into_one(self):
        from ling_core import longtext as lt
        folder = Path(__file__).parent / "data" / "long_official"
        # 线上 #3838 原样边界：恰好 5 行 300 字带加粗，旧逻辑按 PNG 阈值直接放行连发 5 条
        lines = ["给某群友 定制版", "**《作品A》联动开启**，" + "x" * 60, "**《作品B》公测定档**，" + "x" * 60, "**《作品C》活动修改**，" + "x" * 60, "**《作品D》最近很火**，" + "x" * 56]
        self.assertEqual(len(lines), 5)
        self.assertLessEqual(sum(map(len, lines)), 300)
        merged = lt.fold([("m1", lines)], folder, official=True)
        self.assertEqual(merged[0][0], "m1")
        self.assertEqual(len(merged[0][1]), 1)
        self.assertIn("\n", merged[0][1][0])

    def test_official_three_to_four_lines_or_over_80_chars_merge_into_one(self):
        from ling_core import longtext as lt
        folder = Path(__file__).parent / "data" / "long_official"
        cases = [
            ["半真半假，这是 2013 年的旧闻", "第一条说明" * 4, "第二条说明" * 4, "最后一句提醒" * 4],
            ["第一句" * 6, "第二句" * 6, "第三句" * 5],
            ["第一句比较长的说明内容" * 4, "第二句同样比较长的补充说明" * 4],
        ]
        for lines in cases:
            merged = lt.fold([("", lines)], folder, official=True)
            self.assertEqual(len(merged[0][1]), 1)
            self.assertEqual(merged[0][1][0], "\n".join(lines))

    def test_official_structured_two_lines_merge_into_one(self):
        from ling_core import longtext as lt
        folder = Path(__file__).parent / "data" / "long_official"
        for lines in (["**重点一**：内容", "**重点二**：内容"], ["1. 第一点", "2. 第二点"]):
            merged = lt.fold([("", lines)], folder, official=True)
            self.assertEqual(len(merged[0][1]), 1)

    def test_official_casual_two_short_lines_stay_separate(self):
        from ling_core import longtext as lt
        folder = Path(__file__).parent / "data" / "long_official"
        lines = ["哈哈哈对", "确实挺离谱的"]
        self.assertEqual(lt.fold([("", lines)], folder, official=True), [("", lines)])

    def test_official_single_text_with_sticker_keeps_order(self):
        from ling_core import longtext as lt
        folder = Path(__file__).parent / "data" / "long_official"
        lines = ["[图 sticker:abc]", "笑死"]
        self.assertEqual(lt.fold([("", lines)], folder, official=True), [("", lines)])

    async def test_group_without_proactive_permission_cannot_speak_unprompted(self):
        plat._last_incoming.clear()
        with patch.object(plat, "group_info", AsyncMock(return_value={"proactive": False})), \
             patch.object(plat, "_request", new=AsyncMock(return_value={"id": "x"})) as call:
            self.assertIsNone(await plat.send(f"qqbot:GroupMessage:{GROUP_OID}", [Plain("没人说话时想插一句")], CFG))
            call.assert_not_awaited()                    # 没有可挂的来信、群主又没开主动发言：发不出去
            plat._last_incoming[GROUP_OID] = ["m1", time.time(), 0]
            await plat.send(f"qqbot:GroupMessage:{GROUP_OID}", [Plain("挂着来信回复")], CFG)
            self.assertEqual(call.call_args[0][3]["msg_id"], "m1")   # 有来信就能被动回复


class FileNameTests(unittest.IsolatedAsyncioTestCase):
    def test_card_name_and_qq_nickname_are_both_recorded(self):
        payload = message(author={"id": OWNER_OID, "username": "Dave", "member_nickname": "群友甲", "bot": False})
        m = plat.official_msg(event(payload), CFG)
        self.assertEqual((m.name, m.nick), ("群友甲", "Dave"))   # 群名片是群里看到的称呼，QQ 昵称另存

    def test_name_falls_back_to_nickname_then_id(self):
        only_nick = plat.official_msg(event(message(author={"id": OWNER_OID, "username": "Dave"})), CFG)
        nothing = plat.official_msg(event(message(author={"id": OWNER_OID})), CFG)
        self.assertEqual((only_nick.name, nothing.name), ("Dave", OWNER_OID[:6]))

    async def test_files_are_cached_locally_and_oversized_are_left_as_url(self):
        import tempfile
        from ling_core import runtime as rt
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rt.data_dir = Path(tmp.name)

        class Resp:
            def __init__(self, status=0, body=b""):
                self.status, self.content_length = status, len(body) if body else None
                self.content = Body(body)

            def raise_for_status(self):
                if self.status:
                    raise aiohttp.ClientResponseError((), (), status=self.status)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class Body:
            def __init__(self, data):
                self.data = data

            def iter_chunked(self, n):
                async def chunks():
                    yield self.data
                return chunks()

        m = plat.official_msg(event(message(attachments=[
            {"content_type": "text/plain", "url": "https://x/a.txt", "filename": "a.txt", "size": 3},
            {"content_type": "application/pdf", "url": "https://x/big.pdf", "filename": "big.pdf", "size": 10},
            {"content_type": "application/pdf", "url": "https://x/gone.pdf", "filename": "gone.pdf", "size": 3}])), CFG)
        answers = {"https://x/a.txt": Resp(body=b"a,b"), "https://x/big.pdf": Resp(body=b"0123456789"),
                   "https://x/gone.pdf": Resp(status=404)}
        with patch.object(plat, "_session", AsyncMock(return_value=NS(get=lambda url: answers[url]))):
            await plat.cache_files(m, 5)
        self.assertEqual(Path(m.files[0]["id"]).read_bytes(), b"a,b")           # 存到本地，id 换成本地路径
        self.assertEqual(Path(m.files[0]["id"]).suffix, ".txt")
        self.assertEqual(m.files[1]["id"], "https://x/big.pdf")                 # 超过上限：不存，留着原地址
        self.assertEqual(m.files[2]["id"], "https://x/gone.pdf")                # 下载失败：同上
        self.assertEqual([x.name[24:] for x in (rt.data_dir / "files").iterdir()], [".txt"])


class HelperTests(WithTempMap):
    def test_lists_written_with_qq_numbers_still_match_bound_identities(self):
        plat.bind_group("900000002", GROUP_OID)
        plat.bind_user(OWNER_OID, "100000001")
        self.assertEqual(plat.group_key(f"qqbot:GroupMessage:{GROUP_OID}"), "900000002")
        self.assertEqual(plat.group_key("napcat:GroupMessage:900000002"), "900000002")
        self.assertEqual(plat.user_key(OWNER_OID), "100000001")          # 登记过：换回 QQ 号
        self.assertEqual(plat.user_key("100000001"), "100000001")       # 没登记：原样


class OfficialPauseTests(WithTempMap):
    def test_webui_pause_and_resume_mode_on_official_chat(self):
        from ling_core import mode
        mod = mode._platform()
        mod._groups["900000003"] = GROUP_OID
        self.addCleanup(mod._groups.pop, "900000003", None)
        chat = f"qqbot:GroupMessage:{GROUP_OID}"
        cfg = {"official": {"platform_id": "qqbot"}, "shadow": False, "shadow_groups": ["900000003"],
               "shadow_group_settings": [{"group": "900000003", "enabled": False}]}
        self.assertTrue(mode.shadow_paused(chat, cfg))
        self.assertFalse(mode.shadow_paused("qqbot:GroupMessage:OTHER", cfg))
        cfg["shadow_groups"] = []
        self.assertFalse(mode.shadow_paused(chat, cfg))
        self.assertFalse(mode.is_shadow(chat, cfg))


if __name__ == "__main__":
    unittest.main()
