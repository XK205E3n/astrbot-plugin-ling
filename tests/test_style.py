"""说话习惯离线测试：临时 JSON、SQLite 和假宿主，不联网。"""
import numpy  # noqa: F401  记忆模块要用；必须在 patch.dict(sys.modules) 之前导入，否则恢复时被移除、再也加载不了
import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from test_draw import runtime, stubs
from ling_core import platform
from ling_core.transcript import Msg, Transcript

with patch.dict(sys.modules, stubs):
    s = importlib.import_module("ling_core.tools.style")
GROUP, OTHER, OWNER = "qqbot:GroupMessage:G123", "qqbot:GroupMessage:G456", "qqbot:FriendMessage:OID111"


class StyleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = Path(tmp.name)
        transcript = Transcript(data / "chat.db")
        self.addCleanup(transcript.db.close)
        # 官方通道：群号 123/456 对应群 ID，管理员 QQ 111 对应身份 ID OID111（映射是全局的，用完清掉）
        platform._groups.update({"123": "G123", "456": "G456"})
        platform._users["OID111"] = "111"
        self.addCleanup(platform._groups.clear)
        self.addCleanup(platform._users.clear)
        patched = patch.multiple(runtime, data_dir=data, transcript=transcript, create=True,
                                 cfg={"owner_qq": ["111"], "official": {"platform_id": "qqbot"}},
                                 group_names={GROUP: "测试群", OTHER: "另一群"}, send=AsyncMock(), wake=Mock())
        patched.start()
        self.addCleanup(patched.stop)
        plain = patch.object(s.Comp, "Plain", side_effect=lambda text: text, create=True)
        plain.start()
        self.addCleanup(plain.stop)
        self.tool, self.n = s.StyleTool(), 0

    async def call(self, action="propose", chat=GROUP, user="222", request=None, **kw):
        self.n += 1
        if request is None:
            request = str(self.n)
            runtime.transcript.add(Msg(chat, request, self.n, user, "倒立猫", "少说行行行", is_self=user == "self"))
        return await self.tool.call(chat, action, request_msg_id=request, **kw)

    def test_rule_keys(self):
        self.assertEqual(s.rule_key("少说‘挺’"), s.rule_key("少用“挺”这个字"))
        self.assertTrue(s.same_rule("少说‘行行行’", "少说‘行行行’，接话换成‘好’"))
        self.assertTrue(s.same_rule("回短一点", "回 短 一 点"))
        self.assertFalse(s.same_rule("少说‘挺’", "多说‘挺’"))
        self.assertFalse(s.same_rule("短一点", "长一点"))

    async def test_webui_style_approvers_can_be_disabled_independently(self):
        runtime.cfg["style"] = {"owner_users": []}
        result = await self.call(rule="把句子说短一点")
        self.assertIn("未配置习惯审批人", result)
        runtime.send.assert_not_awaited()
        result = await self.call(action="add", chat=OWNER, user="111", group=GROUP, rule="短句")
        self.assertIn("管理员", result)

    async def test_late_clarification_withdraws_only_own_pending_proposal(self):
        await self.call(rule="回短一点")
        for chat, user in ((OTHER, "222"), (GROUP, "333")):
            await self.call("withdraw", chat=chat, user=user, id="1")
            self.assertEqual(s.load()["rules"]["1"]["status"], "pending")
        result = await self.call("withdraw", id="1")
        self.assertIn("已撤回", result)
        self.assertEqual(s.context_block(GROUP), "")
        await self.call("approve", chat=OWNER, user="111", id="1")
        self.assertEqual(s.load()["rules"]["1"]["status"], "withdrawn")
        runtime.wake.assert_not_called()
        await self.call(rule="回短一点")
        await self.call("approve", chat=OWNER, user="111", id="2")
        await self.call("withdraw", id="2")
        self.assertEqual(s.load()["rules"]["2"]["status"], "active")

    async def test_explicit_other_addressee_does_not_create_proposal(self):
        runtime.transcript.add(Msg(GROUP, "other", 1, "222", "猫", "少说两句", mentions=["999"]))
        self.assertIn("未提交", await self.call(request="other", rule="少说两句"))
        self.assertEqual(s.listing(), [])
        runtime.send.assert_not_awaited()

    async def test_propose_decide_and_announce(self):
        result = await self.call(rule="少说“行行行”", reason="为啥老是说行行行啊")
        self.assertIn("确认前不生效", result)
        self.assertIn("管理员确认前不生效", result)
        args = runtime.send.call_args.args
        self.assertEqual(args[0], OWNER)
        self.assertEqual(args[1], [args[2]])
        self.assertIn("倒立猫说：为啥老是说行行行啊", args[2])
        self.assertIn("同意 1", args[2])
        self.assertIn("还在等管理员确认", s.context_block(GROUP))
        self.assertEqual(s.context_block(OTHER), "")
        await self.call(rule="少说“行行行”，换成‘好’")
        runtime.send.assert_awaited_once()
        await self.call("approve", chat=OWNER, user="111", id="#1")
        self.assertEqual(runtime.send.call_args.args[0], OWNER)
        self.assertIn("#1 已生效", runtime.send.call_args.args[2])
        self.assertIn("已经定了，照着做", s.context_block(GROUP))
        self.assertIn("别再提一遍", s.context_block(GROUP))
        self.assertEqual(runtime.wake.call_args.args[0], GROUP)
        self.assertIn("决定照做", runtime.wake.call_args.args[1])
        await self.call("approve", chat=OWNER, user="111", id="1")
        runtime.wake.assert_called_once()
        await self.call("reject", chat=OWNER, user="111", id="1")
        self.assertEqual(s.load()["rules"]["1"]["status"], "removed")
        self.assertEqual(runtime.wake.call_count, 2)
        self.assertIn("温温和和跟大家说一声结果就好", runtime.wake.call_args.args[1])
        self.assertEqual(s.context_block(GROUP), "")

    async def test_only_owner_private_can_change(self):
        await self.call(rule="回短一点")
        for action in ("approve", "reject", "add"):
            for chat, user, request in ((GROUP, "111", None), (OWNER, "222", None),
                                        ("napcat:OtherMessage:111", "111", None),
                                        (OWNER, "111", "missing"), (OWNER, "self", None),
                                        (OWNER, "111", "1")):
                self.assertIn("只有管理员", await self.call(action, chat, user, request, id="1", group="123", rule="多说‘乐’"))
        self.assertEqual(s.load()["rules"]["1"]["status"], "pending")
        runtime.wake.assert_not_called()
        self.assertIn("只在群里", await self.call(chat=OWNER, rule="短点"))
        self.assertIn("消息编号", await self.call(request="missing", rule="短点"))
        self.assertIn("消息编号", await self.call(user="self", rule="短点"))

    async def test_add_lookup_dedup_and_list_scope(self):
        await self.call(rule="少说‘挺’")
        await self.call("add", chat=OWNER, user="111", group="测试群", rule="少用‘挺’这个字")
        self.assertEqual(s.load()["rules"]["1"]["status"], "active")
        await self.call("add", chat=OWNER, user="111", group="123", rule="少说‘挺’")
        await self.call("add", chat=OWNER, user="111", group="另一", rule="多说‘乐’")
        self.assertEqual(len(s.load()["rules"]), 2)
        self.assertIn("另一群」的要求 #2 已生效", runtime.send.call_args.args[2])
        self.assertEqual(runtime.send.await_count, 4)   # 一条待确认通知 + 三次加规则各发一条确认
        self.assertNotIn("多说", await self.call("list"))
        self.assertIn("多说", await self.call("list", chat=OWNER, user="111"))
        self.assertNotIn("多说", await self.call("list", chat=OWNER, user="222"))
        self.assertIn("没找到", await self.call("add", chat=OWNER, user="111", group="不存在", rule="短点"))
        runtime.wake.assert_not_called()

    async def test_limits_rejection_and_persistence(self):
        for i in range(3):
            await self.call(rule=f"习惯{i}")
        self.assertIn("先等等", await self.call(rule="第四条"))
        await self.call("reject", chat=OWNER, user="111", id="1")
        self.assertEqual(s.load()["rules"]["1"]["status"], "rejected")
        self.assertIn("决定不改", runtime.wake.call_args.args[1])
        await self.call(rule="习惯0")
        await self.call(rule="习惯0", chat=OTHER)
        for rid in ("2", "3", "4"):
            await self.call("approve", chat=OWNER, user="111", id=rid)
        for i in range(7):
            await self.call("add", chat=OWNER, user="111", group="123", rule=f"直接加{i}")
        self.assertIn("先别加", await self.call(rule="第十一条"))
        data = json.loads((runtime.data_dir / "group_style.json").read_text("utf-8"))
        record = data["rules"]["2"]
        self.assertEqual((record["session_id"], record["chat"], record["group_name"]), (GROUP, GROUP, "测试群"))
        self.assertGreater(record["decided_at"], 0)
        record["session_id"] = "旧编号"
        s.save(data)
        runtime.group_names.clear()
        self.assertIn("习惯1", s.context_block(GROUP))
        self.assertEqual(s.find_group("测试群"), (GROUP, "测试群"))
        self.assertIn("没有这个编号", await self.call("approve", chat=OWNER, user="111", id="999"))

    async def test_no_owner_stays_pending(self):
        runtime.cfg["owner_qq"] = []
        self.assertIn("确认前不生效", await self.call(rule="回短一点"))
        runtime.send.assert_not_awaited()
        self.assertEqual(s.load()["rules"]["1"]["status"], "pending")

    async def test_propose_blocks_backend_code_formalism(self):
        res = await self.call(rule="不要把普通图片存成表情包，只有真表情包才收")
        self.assertIn("不能用 propose 走形式", res)
        self.assertIn("report_bug", res)
        self.assertEqual(s.load()["rules"], {})
        runtime.send.assert_not_awaited()

    async def test_report_bug_records_feedback_without_creating_group_rule(self):
        res = await self.call(
            action="report_bug",
            issue="自动收表情包会把普通截图和照片收进图库",
            reason="翎好像会把正常的图片存成表情包",
        )
        self.assertIn("后台待修反馈", res)
        self.assertIn("完全没有生效", res)
        self.assertEqual(s.load()["rules"], {})
        self.assertEqual(s.context_block(GROUP), "")
        fb = s.load_feedback()
        self.assertEqual(fb["items"]["1"]["issue"], "自动收表情包会把普通截图和照片收进图库")
        self.assertEqual(runtime.send.call_args.args[0], OWNER)
        self.assertIn("【待改代码反馈 #1】", runtime.send.call_args.args[2])
        self.assertIn("未通过群规生效", runtime.send.call_args.args[2])
        from ling_core import grounding
        self.assertFalse(grounding._has_wording(s.StyleTool.description))
        self.assertNotIn("；", s.StyleTool.description)
        self.assertNotIn(";", s.StyleTool.description)
