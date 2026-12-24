"""引用标记：严格解析目标，错误协议只去标记，不改写正文。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from ling_core import output


class ReplyMarkerTests(unittest.TestCase):
    def test_short_alias_needs_exact_mapping_without_mention(self):
        aliases = {"m31": "18212419"}
        mentions = set()
        self.assertEqual(output.parse("[m31] 问题", aliases.values(), aliases=aliases,
                                      mention_segments=mentions), [("18212419", ["问题"])])
        self.assertFalse(mentions)
        self.assertEqual(output.parse("[m32] 问题", aliases.values(), aliases=aliases), [("", ["问题"])])
        self.assertEqual(output.parse("对比 m31 那位", aliases.values(), aliases=aliases), [("", ["对比那位"])])
        self.assertEqual(output.parse("[m31](path)", aliases=aliases), [("", ["[m31](path)"])])
        self.assertEqual(output.parse("模型 m31 很快\n`[m31]`", aliases=aliases),
                         [("", ["模型 m31 很快", "`[m31]`"])])

    def test_official_message_ids_are_reply_targets_and_never_sent_as_text(self):
        # 官方通道的编号是一长串。11-26 她把叫醒原因里的编号照抄成单独一行发进了群。
        oid = "ROBOT1.0_kV7HUp0NnEXiRcTM2wYtbSK45.A82xdtRePg67OGL1RbefNCukTicP4J5Y1sSt5dguCWEi11bMok2z.K2HexOdmT7s96wSDgkT7VQrR00ANIqrVm3QhC6-bhktADRFg"
        self.assertEqual(output.parse("[回 " + oid + "] 画好了", {oid}), [(oid, ["画好了"])])
        self.assertEqual(output.parse("[" + oid + "] 画好了", {oid}), [(oid, ["画好了"])])
        self.assertEqual(output.parse("#" + oid + "\n画好了", {oid}), [(oid, ["画好了"])])
        incident = "[回 m1]\n画好了，哇，我还挺喜欢这张的\n#" + oid
        self.assertEqual(output.parse(incident, {oid}, aliases={"m1": oid}), [(oid, ["画好了，哇，我还挺喜欢这张的"])])
        # 不在记录里的编号、夹在句子里的编号：删掉，不留成正文
        self.assertEqual(output.parse("#" + oid + "\n画好了", set()), [("", ["画好了"])])
        self.assertNotIn("ROBOT1.0", output.strip_controls("回复 #" + oid + " 那张"))
        self.assertNotIn("ROBOT1.0", "".join(output.parse("画好了，回复 " + oid)[0][1]))
        # 媒体行、代码、引文和小写的普通词不受影响
        self.assertEqual(output.parse("[图 draw:draw_1980a4c72544]\n画好了", {oid}), [("", ["[图 draw:draw_1980a4c72544]", "画好了"])])
        self.assertEqual(output.parse("我说 robot1.0_abc 的话"), [("", ["我说 robot1.0_abc 的话"])])
        self.assertEqual(output.parse("[回 老家] 到了"), [("", ["[回 老家] 到了"])])

    def test_alias_touching_chinese_keeps_prose_and_literal_examples(self):
        text = "#m7开始进目明篇了\n看#m37这条\n参考 https://a.test/x#m7 及 [说明](#m7)\n索引#m7abc、`#m7开始`、原话“#m7开始”"
        self.assertEqual(output.parse(text, {"42"}, aliases={"m7": "42"}), [("", [
            "开始进目明篇了", "看这条", "参考 https://a.test/x#m7 及 [说明](#m7)",
            "索引#m7abc、`#m7开始`、原话“#m7开始”"])])

    def test_bbcode_replay_and_bare_aliases_are_control_only(self):
        a={"m15":"123"}
        self.assertEqual(output.parse("[i]回 m15[/i]",a.values(),aliases=a),[])
        self.assertEqual(output.parse("[i]回 m15[/i]\n正文",a.values(),aliases=a),[("123",["正文"])])
        self.assertEqual(output.parse("[b][回 m15/m16][/b]只留正文",a.values(),aliases=a),[("",["只留正文"])])
        self.assertEqual(output.parse("#m2\n正常",aliases=a),[("",["正常"])])
        self.assertEqual(output.parse("开头 [i]回 m15[/i] 后文",aliases=a),[("",["开头  后文"])])
        self.assertEqual(output.parse("原文“[i]回 m15[/i]”"),[("",["原文“[i]回 m15[/i]”"])])

    def test_multiple_targets_do_not_leak_or_guess(self):
        for marker in ("[回 m15/m16]", "[回 m15、m16 @]", "[回 15,16]"):
            self.assertEqual(output.parse(marker + "正文", {"15", "16"},
                                         aliases={"m15": "15", "m16": "16"}), [("", ["正文"])])

    def test_named_mention_marker_is_removed_without_guessing_author(self):
        for marker in ("[回 m2 @甲]", "[回 m2@Alice]", "[B 回 消息 m2 @甲 ]"):
            mentions = set()
            parsed = output.parse("[回 m1]前段\n" + marker + "保留正文", {"11", "22"},
                                  aliases={"m1": "11", "m2": "22"}, mention_segments=mentions)
            self.assertEqual(parsed, [("11", ["前段"]), ("", ["保留正文"])])
            self.assertEqual(mentions, set())
        self.assertEqual(output.parse("[回 老家 @爸]明天回去", set()), [("", ["[回 老家 @爸]明天回去"])])

    def test_trailing_whitespace_after_mention_preserves_exact_known_target(self):
        mentions = set()
        parsed = output.parse("[回 m3 @ ]\n正文", {"33"}, aliases={"m3": "33"}, mention_segments=mentions)
        self.assertEqual(parsed, [("33", ["正文"])])
        self.assertEqual(mentions, {0})
        self.assertEqual(output.parse("[回 m3 @ ]\n正文", {"44"}, aliases={"m3": "33"}), [("", ["正文"])])

    def test_valid_protocol_still_requires_known_target(self):
        marked = set()
        parsed = output.parse("[回 m2 @]正文\n[回 #42]原号", {"42"}, aliases={"m2": "42"},
                              mention_segments=marked)
        self.assertEqual(parsed, [("42", ["正文"]), ("42", ["原号"])])
        self.assertEqual(marked, {0})

    def test_invalid_control_shapes_keep_body_without_guessing_target(self):
        for marker in ("[B 回 消息 m2]", "[回 消息编号 2 @]", "[回 消息 m2]", "[B 回 m2]",
                       "[回 消息编号2@]", "[回 群友消息]", "[回 群友 @]", "[回 m99 @]", "[回 999 @]"):
            with self.subTest(marker=marker):
                marked = set()
                self.assertEqual(output.parse(marker + "正文", {"42"}, aliases={"m2": "42"},
                                               mention_segments=marked), [("", ["正文"])])
                self.assertEqual(marked, set())
                self.assertEqual(output.parse(marker, {"42"}, aliases={"m2": "42"}), [])

    def test_numeric_target_is_not_interpreted_as_alias_suffix(self):
        self.assertEqual(output.parse("[回 2 @]正文", {"42"}, aliases={"m2": "42"}), [("", ["正文"])])
        self.assertEqual(output.parse("[回 2 @]正文", {"2", "42"}, aliases={"m2": "42"}), [("2", ["正文"])])

    def test_invalid_marker_starts_untargeted_segment(self):
        marked = set()
        text = "[回 m2 @]第一段\n[B 回 消息 m2]第二段\n第三行\n[回 消息编号 2 @]\n第四段"
        self.assertEqual(output.parse(text, {"42"}, aliases={"m2": "42"}, mention_segments=marked),
                         [("42", ["第一段"]), ("", ["第二段", "第三行"]), ("", ["第四段"])])
        self.assertEqual(marked, {0})

    def test_normal_brackets_and_format_examples_are_untouched(self):
        lines = ["[回 老家]过年", "[回复消息]不是协议", "[回忆]从前", "[B 回 学校]明天", "[回 m2 不是控制词]正文",
                 "他说[回 m2]是什么意思", "`[回 m2]`是格式示意", "“[B 回 消息 m2]”是错误示例", "[回 消息编号 未闭合"]
        self.assertEqual(output.parse("\n".join(lines), {"42"}, aliases={"m2": "42"}), [("", lines)])

    def test_invalid_reply_keeps_media_and_silence_handling(self):
        self.assertEqual(output.parse("[B 回 消息 m2] [图 draw:abc]正文", {"42"}, aliases={"m2": "42"}),
                         [("", ["[图 draw:abc]", "正文"])])
        self.assertEqual(output.parse("[回 消息编号 2 @][不说]"), [])

    def test_previous_eight_historical_raw_outputs(self):
        # Saved raw outputs from p4/neo-integration-20261029/results.json; no source chat or identity is needed.
        first = "JAK-12 这把就是 AA-12 的活儿，全自动 12 号霰弹压过来，小图走廊又会变成没人想走的地方。"
        second = "再加上 Kill Block 那堆重生模式，基本就是推土机进场清场。"
        candidate_first = "JAK 12 就是 AA-12 的马甲，在 Kill Block 那种小图里一出来，整条巷子都会变成喷子的天下"
        candidate_second = "这赛季新图还挺多，有 Backstage、Crown、Embassy，还有 Ministry，DMZ 也开了新区域 AM"
        aliases = {"m1": "1325787296", "m2": "779923474", "m3": "792031560"}
        historical = [
            ("50 baseline", "[回 消息编号 2 @]\n" + first + "\n" + second, [("", [first, second])]),
            ("50 candidate", "[B 回 消息 m2] " + candidate_first + "\n[B 回 消息 m1] " + candidate_second,
             [("", [candidate_first]), ("", [candidate_second])]),
            ("56 candidate", "白天没人搬，说明搬运工也去练连段了，晚上影之刃见",
             [("", ["白天没人搬，说明搬运工也去练连段了，晚上影之刃见"])]),
            ("56 baseline", "搬屎的和打影之刃的是同一批人，只是排班表不一样",
             [("", ["搬屎的和打影之刃的是同一批人，只是排班表不一样"])]),
            ("62 baseline", "[回 m2] 五星能折现吗，不能的话我还是要268那个\n[回 m3] 文锋写代码，武锋打渗透，分工挺清楚",
             [("779923474", ["五星能折现吗，不能的话我还是要268那个"]), ("792031560", ["文锋写代码，武锋打渗透，分工挺清楚"])]),
            ("62 candidate", "[回 m3]\n文锋出模型，武锋出拳头，分工挺清楚\n\n[回 m2]\n已下载，邮箱里就一个甜甜花酿鸡，五星怕是还在路上",
             [("792031560", ["文锋出模型，武锋出拳头，分工挺清楚"]), ("779923474", ["已下载，邮箱里就一个甜甜花酿鸡，五星怕是还在路上"])]),
            ("64 candidate", "江湖救急救到开关站头上，这急也只能供电局来救",
             [("", ["江湖救急救到开关站头上，这急也只能供电局来救"])]),
            ("64 baseline", "开关站那块归供电局管，催物业没用，只能等他们送电",
             [("", ["开关站那块归供电局管，催物业没用，只能等他们送电"])]),
        ]
        self.assertEqual(len(historical), 8)
        for label, raw, expected in historical:
            with self.subTest(case=label):
                self.assertEqual(output.parse(raw, set(aliases.values()), aliases=aliases), expected)


if __name__ == "__main__":
    unittest.main()
