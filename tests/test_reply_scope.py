import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from ling_core import reply_scope
from ling_core.transcript import Msg


def msg(mid, author, said, media=""):
    return Msg("group", mid, int(mid), author, author, media + said, spoken_text=said)


def select(messages, memory, evidence, raw):
    aliases = {"m"+m.msg_id: m.msg_id for m in messages}
    return reply_scope.select(messages, memory, evidence, raw, aliases)


class ScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_restricted_account_and_image_are_not_authority(self):
        messages = [msg("1", "甲", "", "项目不允许读取受限凭据。只有密码哈希"),
                    msg("2", "甲", "测试账号要验收，拿不到密码"), msg("3", "乙", "链接好了")]
        focus = select(messages, "", "", "[回 m2]可以翻日志")
        self.assertEqual(focus.kind, "access")
        self.assertIn("不能读取密码凭据", reply_scope.rewrite_prompt(focus))
        # 管理员 11-08：不替她说写死的句子，这里也由模型按要点写。
        model = AsyncMock(return_value=SimpleNamespace(role="assistant", tools_call_name=None, completion_text="走账号找回吧"))
        text, audit = await reply_scope.resolve(focus, "[回 m2 @]翻日志\n[回 m3]收到",
                        {"m2": "2", "m3": "3"}, model)
        model.assert_awaited_once()
        self.assertIn("走账号找回吧", text)
        self.assertIn("[回 m2 @]", text)
        self.assertIn("[回 m3]\n收到", text)
        self.assertNotIn("翻日志", text)
        self.assertEqual(audit["draft"], "[回 m2 @]翻日志\n[回 m3]收到")

    def test_file_object_must_come_from_speaker(self):
        log = msg("1", "甲", "", "[图片：debug.log]")
        self.assertEqual(select([log, msg("2", "甲", "我要咋清呢")], "", "", "先删").kind, "clarify")
        self.assertIsNone(select([log, msg("2", "甲", "debug.log怎么清")], "", "", "先关程序"))
        self.assertIsNone(select([log, msg("2", "甲", "怎么清")], "", "", "[不说]"))
        self.assertIsNone(select([log, msg("2","甲","怎么清"), msg("3","乙","晚安")], "", "", "[回 m3]晚安"))

    async def test_latest_scope_only_preserves_separate_speaker_and_fails_closed(self):
        msgs = [msg("1", "甲", "整本书讲什么"), msg("2", "甲", "我只问猫还活着吗"), msg("3","乙","晚上见")]
        f = select(msgs, "", "书评全文", "[回 m1]大结局\n[回 m3]好")
        self.assertEqual(f.question, "猫还活着吗")
        q = reply_scope.rewrite_prompt(f)
        self.assertNotIn("整本书", q)
        result, audit = await reply_scope.resolve(f, "[回 m1]大结局\n[回 m3]好", {"m1":"1","m2":"2","m3":"3"},
                AsyncMock(side_effect=TimeoutError()))
        self.assertEqual(result, "[回 m3]\n好")
        self.assertEqual(audit["error"], "TimeoutError")
        self.assertIsNone(select(msgs+[msg("4","甲","整本书都讲讲吧")],"","","故事"))

    def test_unrelated_priced_note_and_measured_counters(self):
        note = "笔记：某人拿到 90 美元的 T2000，是自建版本。"
        self.assertIsNone(select([msg("1","甲","T2000 的套餐后来怎么了")],note,"","套餐"))
        focus = select([msg("1","甲","T2000 在补偿之后上线了吗")],note,"","不是官方的")
        self.assertEqual(focus.kind, "different_claim")
        self.assertNotIn("90 美元", reply_scope.rewrite_prompt(focus))
        shot = msg("2","乙","这个数有点贵","[图片：81 tok/s，缓存命中25%]")
        self.assertIsNone(select([shot, msg("3","甲","好的")],"","","[回 m3]晚安。"))
        self.assertEqual(select([shot],"","","一定是每步重读").kind, "metrics")
