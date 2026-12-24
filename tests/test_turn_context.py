"""Conversation selection and candidate repetition regressions."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from ling_core import output, prompt, turn_context  # noqa: E402
from ling_core.transcript import Msg  # noqa: E402


def msg(mid, at, text, **kw):
    return Msg(chat="g", msg_id=str(mid), time=at, user_id="u", name="作者", text=text, **kw)


class TurnContextTests(unittest.TestCase):
    def test_reply_to_someone_elses_answer_does_not_reopen_the_old_question(self):
        question = msg(1, 1, "套餐推荐吗")
        reply = msg(2, 2, "@甲212 块钱 60 个 token", reply_to="1", mentions=["other"])
        self.assertEqual(turn_context.reply_targets([reply], [question, reply]), {"2"})
        reply.text = "@甲那适合什么用量呢"
        self.assertEqual(turn_context.reply_targets([reply], [question, reply]), {"1", "2"})
        reply.text, reply.at_self = "翎，再解释", True
        self.assertEqual(turn_context.reply_targets([reply], [question, reply]), {"1", "2"})

    def test_read_boundary_excludes_equal_tail_and_preserves_old_quote(self):
        msgs = [msg(1, 1700000000, "已读尾消息"),
                msg(2, 1700000001, "新的明确引用", reply_to="1")]
        refs = turn_context.aliases(msgs)
        for kwargs in ({}, {"new_ids": {"2"}}):
            rendered = prompt.render(msgs, msgs[0].time, aliases=refs, **kwargs)
            marker = rendered.index("【下面是你上次看过之后新收到的消息】")
            self.assertLess(rendered.index("#m1 作者"), marker)
            self.assertGreater(rendered.index("#m2 作者"), marker)
            self.assertIn("[引用 #m1 作者：已读尾消息]", rendered)
        self.assertIn("【没有新消息】", prompt.render(msgs[:1], msgs[0].time))

    def test_explicit_new_ids_are_authoritative_even_at_equal_timestamp(self):
        msgs = [msg(1, 1700000000, "已读"), msg(2, 1700000000, "指定的新消息")]
        rendered = prompt.render(msgs, 1700000000, new_ids={"2"})
        self.assertLess(rendered.index("#1 作者"), rendered.index("【下面是你上次看过"))
        self.assertGreater(rendered.index("#2 作者"), rendered.index("【下面是你上次看过"))
        self.assertIn("【没有新消息】", prompt.render(msgs, 0, new_ids=set()))

    def test_recent_unread_and_recursive_quotes(self):
        msgs = [msg(1, 0, "旧话题"), msg(2, 10, "旧引用", reply_to="1"),
                msg(3, 20, "无关老话题"), msg(4, 9800, "新话", reply_to="2"),
                msg(5, 9900, "表情"), msg(6, 100, "未读")]
        with patch.object(turn_context, "MIN_LINES", 1):
            self.assertEqual([m.msg_id for m in turn_context.select_context(msgs, 50, 10000)],
                             ["1", "2", "4", "5", "6"])
            self.assertEqual([m.msg_id for m in turn_context.select_context(msgs[:3] + msgs[4:5], 9800, 10000)], ["5"])

    def test_quiet_chat_keeps_recent_lines_but_not_beyond_twelve_hours(self):
        now = 200000
        msgs = [msg(1, now - 13 * 3600, "昨天的"), msg(2, now - 5 * 3600, "早上的"), msg(3, now - 10, "刚才的")]
        self.assertEqual([m.msg_id for m in turn_context.select_context(msgs, now, now)], ["2", "3"])

    def test_alias_ids_rewrites_raw_ids_in_wake_reasons(self):
        first = msg("ROBOT1.0_aaaa-1.x!", 1, "画一张你自己")
        refs = turn_context.aliases([first])
        reason = "你答应给 管理员 画的图画好了：[图 draw:draw_1]。回复 #" + first.msg_id + "，用你自己的话告诉他"
        self.assertEqual(turn_context.alias_ids(reason, refs, [first]),
                         "你答应给 管理员 画的图画好了：[图 draw:draw_1]。回复 #m1，用你自己的话告诉他")
        self.assertEqual(refs, {"m1": first.msg_id})
        # 编号在聊天记录里、但这一轮选的上下文没带上它：补一个别名，补进的还是这张表
        other = msg("ROBOT1.0_bbbb_2", 2, "早")
        self.assertEqual(turn_context.alias_ids("回复 #" + other.msg_id, refs, [first, other]), "回复 #m2")
        self.assertEqual(refs, {"m1": first.msg_id, "m2": other.msg_id})
        self.assertEqual(turn_context.alias_ids("回复 #" + first.msg_id, {}, [first]), "回复 #m1")
        self.assertEqual(turn_context.alias_ids("群里刚有了新消息。", refs, [first, other]), "群里刚有了新消息。")

    def test_aliases_round_trip_and_invalid_never_guessed(self):
        msgs = [msg(913035753, 1700000001, "原文"), msg(2, 1700000002, "接话", reply_to="913035753")]
        refs = turn_context.aliases(msgs)
        rendered = prompt.render(msgs, 1700000002, aliases=refs)
        self.assertIn("#m1 作者", rendered)
        self.assertIn("[引用 #m1 作者：原文]", rendered)
        self.assertNotIn("#913035753", rendered)
        parsed = output.parse("[回 m1 @] 好\n[回 m3] 未知\n[回 913035752] 错号\n[回 913035753] 原号",
                              {m.msg_id for m in msgs}, aliases=refs)
        self.assertEqual(parsed, [("913035753", ["好"]), ("", ["未知"]), ("", ["错号"]), ("913035753", ["原号"])])

    def test_actual_and_unsent_advice_repeats_preserve_other_lines(self):
        sent = ["要是家里冰箱还开着，就别反复开，撑的时间比你想的长"]
        shadow = ["这种耐心等待等于没说，直接打 95598 报抢修，能问出预计复电时间"]
        indexed = [(0, ("", ["家里冰箱这期间别反复开，比你想的能撑", "哦豁", "[图 draw:abc]",
                             "急着进影境就打 95598 报抢修，能问出预计复电时间，比在群里等耐心等待实在"]))]
        kept, rejected = turn_context.filter_repeats(indexed, [msg(1, 1, "哦豁")], sent, shadow)
        self.assertEqual(kept, [(0, ("", ["哦豁", "[图 draw:abc]"]))])
        self.assertEqual([r["reason"] for r in rejected], ["repeat_sent", "repeat_shadow"])

    def test_repeated_sentence_with_new_actionable_clause_is_kept(self):
        old = "建议先检查一下设备连接和电源状态，确认网络有没有断开"
        new = old + "，如果还是连不上就联系运营商申请上门维修"
        indexed = [(0, ("", [new]))]
        self.assertEqual(turn_context.filter_repeats(indexed, [], [old], []), (indexed, []))

    def test_changed_numbers_negation_and_correction_are_kept(self):
        old = "预计停电两个小时，家里的冰箱这期间别反复开"
        candidates = ["预计停电两个小时，家里的冰箱这期间反复开",
                      "更正：预计停电两个小时，家里的冰箱这期间别反复开"]
        old_number = "预计停电 2 小时，家里的冰箱这期间别反复开"
        candidates.append("预计停电 4 小时，家里的冰箱这期间别反复开")
        candidates.append("预计停电四个小时，家里的冰箱这期间别反复开")
        indexed = [(0, ("", candidates))]
        self.assertEqual(turn_context.filter_repeats(indexed, [], [old, old_number], []), (indexed, []))

    def test_volunteered_meme_segments_keep_sticker_and_archive_media_lines(self):
        sticker_line = f"[图 sticker:{'a' * 64}]"
        keep_line = "[图 keep:e414e2a1f61a]"
        meme = msg("m1", 10, "[图片]", meme_image=True, spoken_text="")
        meme.chat = "qqbot:GroupMessage:g"
        self.assertEqual(
            turn_context.brief_meme_segments([(0, ("m1", [sticker_line]))], [meme]),
            [(0, ("m1", [sticker_line]))],
        )
        self.assertEqual(
            turn_context.brief_meme_segments([(0, ("m1", ["笑死", sticker_line]))], [meme]),
            [(0, ("m1", ["笑死", sticker_line]))],
        )
        self.assertEqual(
            turn_context.brief_meme_segments([(0, ("m1", [keep_line, "很长的多余解释" * 5]))], [meme]),
            [(0, ("m1", [keep_line]))],
        )

    def test_meme_post_recognizes_official_face_tag(self):
        face = msg("f1", 10, "[表情:捂脸]", spoken_text="")
        self.assertTrue(turn_context.meme_post(face))

    def test_direct_question_and_reask_preserve_repeat(self):
        old = "家里冰箱这期间别反复开，比你想的能撑"
        indexed = [(0, ("42", [old]))]
        for message in (msg(42, 1, "冰箱怎么处理？"), msg(42, 1, "再说一遍", at_self=True)):
            self.assertEqual(turn_context.filter_repeats(indexed, [message], [old], []), (indexed, []))
        private = msg(42, 1, "再说一遍")
        private.chat = "napcat:FriendMessage:42"
        untargeted = [(0, ("", [old]))]
        self.assertEqual(turn_context.filter_repeats(untargeted, [private], [old], []), (untargeted, []))
        self.assertEqual(turn_context.filter_repeats([(0, ("", ["好啊"]))], [], ["好啊"], [])[0], [(0, ("", ["好啊"]))])


if __name__ == "__main__":
    unittest.main()
