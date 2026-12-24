"""v3.45 说话调整：句尾句号、消息时间、强制字眼。"""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

from ling_core import grounding, output, prompt  # noqa: E402
from ling_core.transcript import Msg  # noqa: E402

T = 1_800_000_000.0


def msg(seconds_ago, user="u", text="hi", **kw):
    return Msg(chat="g", msg_id=f"{user}{seconds_ago}", time=T - seconds_ago, user_id=user, name=user, text=text, **kw)


class PeriodTests(unittest.TestCase):
    def test_final_period_goes_and_other_marks_stay(self):
        self.assertEqual(output.no_final_period([("m", ["好的。", "真的吗？", "太好了！", "两句。第二句。"])]),
                         [("m", ["好的", "真的吗？", "太好了！", "两句。第二句"])])

    def test_code_block_and_lone_period_stay(self):
        self.assertEqual(output.no_final_period([("", ["```", "a。", "```", "。"])]), [("", ["```", "a。", "```", "。"])])


class RenderTests(unittest.TestCase):
    def test_every_line_says_how_old_and_old_part_is_marked(self):
        text = prompt.render([msg(7200, text="老话题"), msg(120, text="新话题")], new_from=T, now=T)
        self.assertIn("2小时前", text)
        self.assertIn("2分钟前", text)
        self.assertLess(text.index("【下面是半小时以前的旧消息"), text.index("老话题"))
        self.assertLess(text.index("老话题"), text.index("【最近半小时的消息】"))
        self.assertLess(text.index("【最近半小时的消息】"), text.index("新话题"))

    def test_no_marker_when_everything_is_recent(self):
        self.assertNotIn("半小时", prompt.render([msg(60)], new_from=T, now=T))

    def test_mentions_show_names_and_her_lines_say_who_she_answered(self):
        other = msg(90, user="甲", text="@乙 你好", mentions=["乙号"])
        target = msg(100, user="乙", text="问题")
        mine = Msg(chat="g", msg_id="me", time=T - 50, user_id="ling", name="翎", text="回答", is_self=True, source_msg_id=target.msg_id)
        target.user_id = "乙号"
        text = prompt.render([target, other, mine], new_from=T, now=T)
        self.assertIn("[本条 @ 的是乙，不是对翎说的]", text)
        self.assertIn("翎（你）（回乙）", text)


class ForcedWordingTests(unittest.TestCase):
    tics = re.compile(grounding._TICS)

    def test_marked_phrases_are_caught(self):
        for line in ("只能在群里出字", "真正悬着的是他", "这账摊得不太平", "字就摆在那", "311 个数字我不出。", "这活我不接", "反复探内网", "每分钟敲一次百度",
                     "跑完把最慢那次报你", "八股我认，刚才", "不敢替她认", "那不叫大家都有版权，是大家都没授权", "版权没消失，只是挪了地方",
                     "游戏先记账，陪你聊满", "内容我先记着了，真没了也能给你讲",
                     "这种要求也照接，Grok 脾气是真好", "这事我先接手"):
            with self.subTest(line=line):
                self.assertTrue(self.tics.search(line))

    def test_ordinary_words_are_left_alone(self):
        for line in ("这里报错了", "有人举报你", "我认识他", "确认一下", "我承认了", "看不出来", "出字幕了", "探索一下", "侦探一下", "不接受", "敲门", "摆烂了", "没问题，只是有点慢",
                     "直接发出来", "接下来看情况", "链接发我", "接口超时了", "接着聊"):
            with self.subTest(line=line):
                self.assertFalse(self.tics.search(line))


class PromptHygieneTests(unittest.TestCase):
    def test_prompts_and_persona_have_no_semicolons_emdash_warmup_or_ai_tics(self):
        persona_text = (Path(__file__).resolve().parents[1] / "plugins/ling_core/assets/persona.md").read_text("utf-8")
        built = prompt.system_prompt(persona_text, group_name="测试群", reason="群里刚有了新消息。",
                                     extra=[], model="deepseek", owners=["100000001"], owner_ids=["oid-1"])
        chunks = [
            persona_text,
            prompt.BEFORE_SPEAKING,
            prompt.OUTPUT_RULES,
            prompt.EVIDENCE_RULES,
            prompt.BEHAVIOR_CHANGE_RULES,
            prompt.INTERJECT_HINT,
            prompt.LAST_CHECK,
            built,
        ]
        for idx, text in enumerate(chunks):
            with self.subTest(idx=idx):
                self.assertNotIn("；", text)
                self.assertNotIn(";", text)
                self.assertNotIn("——", text)
                self.assertNotIn("暖场", text)
                self.assertFalse(grounding._has_wording(text))

    def test_anti_spoiler_rule_present_across_persona_and_prompts(self):
        persona_text = (Path(__file__).resolve().parents[1] / "plugins/ling_core/assets/persona.md").read_text("utf-8")
        for label, chunk in (
            ("persona", persona_text),
            ("OUTPUT_RULES", prompt.OUTPUT_RULES),
            ("BEFORE_SPEAKING", prompt.BEFORE_SPEAKING),
            ("INTERJECT_HINT", prompt.INTERJECT_HINT),
            ("LAST_CHECK", prompt.LAST_CHECK),
        ):
            with self.subTest(layer=label):
                self.assertIn("剧透", chunk)
                self.assertIn("小说", chunk)
                self.assertIn("电影", chunk)
                self.assertIn("动漫", chunk)

    def test_no_empty_writing_promise_rule_present(self):
        persona_text = (Path(__file__).resolve().parents[1] / "plugins/ling_core/assets/persona.md").read_text("utf-8")
        for label, chunk in (
            ("persona", persona_text),
            ("OUTPUT_RULES", prompt.OUTPUT_RULES),
            ("BEFORE_SPEAKING", prompt.BEFORE_SPEAKING),
            ("LAST_CHECK", prompt.LAST_CHECK),
        ):
            with self.subTest(layer=label):
                self.assertIn("后台续写", chunk)
                self.assertIn("写完发你", chunk)
        self.assertIn("急哭了", persona_text)


if __name__ == "__main__":
    unittest.main()
