"""接管插件里不依赖宿主的部分：叫醒时机、输出解析、记录渲染。"""
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

from ling_core import output, prompt  # noqa: E402
from ling_core.schedule import wake_delay  # noqa: E402
from ling_core.transcript import Msg, Transcript  # noqa: E402

T = 1_800_000_000.0


def msg(t, user="a", text="hi", **kw):
    return Msg(chat="g", msg_id=str(int(t)), time=T + t, user_id=user, name=user, text=text, **kw)


class WakeTests(unittest.TestCase):
    def test_meme_flood_waits_but_addressed_and_mixed_questions_wake(self):
        from ling_core import turn_context
        chat="napcat:GroupMessage:g"
        def post(i,text="",**kw):
            return Msg(chat,str(i),T+i,"u","群友",text,spoken_text=text,**kw)
        old=post(0,"刚才的回复",is_self=True)
        memes=[post(i,meme_image=True,images=["x"]) for i in range(1,8)]
        laugh=post(8,"哈哈哈"); stars=post(9);stars.text="[表情]"
        batch=memes+[laugh,stars]
        self.assertIsNone(wake_delay([old]+batch,batch,talk_value=1,names=["翎"],now=T+12))
        ask=post(10,"这图什么意思",at_self=True)
        self.assertEqual(wake_delay([old]+batch+[ask],batch+[ask],talk_value=.2,names=["翎"]),0)
        self.assertEqual(turn_context.meme_reply_inputs(batch+[ask],batch+[ask]),[ask])
        news=post(10,"项目上线了")
        self.assertEqual(turn_context.meme_reply_inputs(batch+[news],batch+[news]),[news])
        self.assertIsNone(wake_delay(batch+[news],[news],talk_value=.2,names=["翎"],now=T+12))
        ping=post(0,at_self=True);ping.text="@翎"
        self.assertEqual(wake_delay([ping,memes[0]], [ping,memes[0]],talk_value=.2,names=["翎"]),0)
        to_other=post(10,"你看这个",mentions=["other"])
        self.assertEqual(turn_context.meme_reply_inputs([memes[-1],to_other],[memes[-1],to_other]),[])
        ordinary=post(11,images=["screenshot"])
        self.assertEqual(turn_context.meme_reply_inputs([ordinary],[ordinary]),[ordinary])
        memes[0].chat="napcat:FriendMessage:u"
        self.assertEqual(turn_context.meme_reply_inputs(memes,memes),[memes[0]])

    def test_relevant_memes_get_spaced_opportunities_not_a_blanket_mute(self):
        from ling_core import turn_context as tc
        with tempfile.TemporaryDirectory() as folder:
            from_path=Path(folder)/"chat.db"
            log=Transcript(from_path)
            chat="napcat:GroupMessage:test"
            def meme(ident,time,topic=True,words=""):
                return Msg(chat,ident,time,"u","测试",words+"[图片]",spoken_text=words,
                           images=[ident],meme_image=True,meme_interest=topic)
            def admit(m):
                if tc.can_offer_meme(m,log.recent(m.chat),["翎"]):
                    m.meme_offer=log.offer_meme(m)
                log.add(m)
                return tc.meme_reply_inputs(log.recent(m.chat),[m],["翎"])
            try:
                gossip=meme("g",T,False,words="AI生成的奇葩相亲故事")
                self.assertEqual(admit(gossip),[])
                first=meme("t",T+1)
                self.assertEqual(admit(first),[first])
                self.assertIsNotNone(wake_delay([first],[first],talk_value=.2,names=["翎"],now=T+1))
                log.db.close()
                log=Transcript(from_path)
                burst=meme("burst",T+5)
                self.assertEqual(admit(burst),[])
                ask=meme("q",T+6,False,words="这图是什么梗")
                self.assertEqual(admit(ask),[ask])
                directed=meme("at",T+7,False);directed.at_self=True
                self.assertEqual(admit(directed),[directed])
                other=meme("other",T+605);other.mentions=["another"]
                self.assertEqual(admit(other),[])
                repost=meme("repost",T+606)
                repost.images=first.images
                self.assertEqual(admit(repost),[])
                caption=meme("cap",T+607,False,"这个机器人的抓取算法绕远了")
                self.assertEqual(admit(caption),[caption])
                self.assertEqual(tc.brief_meme_segments([(0,("cap",["第一句","再解释半天"]))],[caption]),
                                 [(0,("cap",["第一句"]))])
            finally:log.db.close()

    def test_volunteered_meme_reply_is_one_whole_short_line(self):
        from ling_core import turn_context
        m=Msg("napcat:GroupMessage:g","photo",T,"u","u","@翎[图片]",spoken_text="",meme_image=True,at_self=True)
        rows=[(0,("photo",["笑死","补三行分析。"])),(1,("photo",["又来一条"]))]
        self.assertEqual(turn_context.brief_meme_segments(rows,[m]),[(0,("photo",["笑死"]))])
        self.assertEqual(turn_context.brief_meme_segments([(0,("",["很长的解说"*10]))],[m]),[])
        q=Msg(m.chat,"ask",T+1,"v","v","梗的出处是什么",spoken_text="梗的出处是什么",reply_to="photo")
        self.assertEqual(turn_context.brief_meme_segments(rows,[m,q]),rows)

    def test_at_quote_and_name_wake_now(self):
        self.assertEqual(wake_delay([], [msg(0, at_self=True)], talk_value=0.2, names=["翎"]), 0.0)
        self.assertEqual(wake_delay([], [msg(0, text="翎你看")], talk_value=0.2, names=["翎"]), 0.0)
        mine = msg(0, user="self", is_self=True)
        mine.msg_id = "s1"
        self.assertEqual(wake_delay([mine], [msg(5, reply_to="s1")], talk_value=0.2, names=[]), 0.0)

    def test_name_inside_weapon_word_is_not_an_immediate_call(self):
        message = msg(0, text="主要我喜欢雁翎刀")
        self.assertIsNone(wake_delay([message], [message], talk_value=.2, names=["翎"], now=T))
        message.text = "翎你看这个"
        self.assertEqual(wake_delay([message], [message], talk_value=.2, names=["翎"], now=T), 0)
        message.text, message.at_self = "还有这条", True
        self.assertEqual(wake_delay([message], [message], talk_value=.2, names=["翎"], now=T), 0)

    def test_threshold_and_idle_compensation(self):
        history = [msg(i * 60) for i in range(6)]                     # 平均一分钟一条
        self.assertEqual(wake_delay(history, history[-5:], talk_value=0.2, names=[], now=T + 300), 0.0)
        pending = history[-1:]
        self.assertAlmostEqual(wake_delay(history, pending, talk_value=0.2, names=[], now=T + 310), 230.0)
        self.assertIsNone(wake_delay(history, [], talk_value=0.2, names=[]))          # 纯沉默不叫醒

    def test_right_after_she_spoke_anyone_waits_at_most_a_minute(self):
        """10-22：翎刚说完 25 秒 Bob 接话，原来要等 941 秒。"""
        history = [msg(0, "x"), msg(600, "self", is_self=True), msg(625, "lys")]
        self.assertAlmostEqual(wake_delay(history, history[-1:], talk_value=0.2, names=[], now=T + 630), 55.0)

    def test_people_still_talking_to_her_get_answered_within_twelve_seconds(self):
        """11-07：管理员回她「按红色按钮的」「？」没 @，都等满 60 秒。判断还在跟她说的，等 8 秒、连发最多 12 秒（管理员定）。"""
        from ling_core.schedule import followup_candidate
        ask = msg(0, "boss", "发一下收藏夹的图", at_self=True)
        reply = msg(10, "self", "你要哪张？", is_self=True, source_msg_id="0")
        answer = msg(30, "boss", "按红色按钮的")
        history = [ask, reply, answer]
        self.assertTrue(followup_candidate(history, answer, ["翎"]))
        self.assertAlmostEqual(wake_delay(history, [answer], talk_value=0.2, names=["翎"], now=T + 30), 60.0)  # 还没判断
        answer.to_ling = True
        self.assertFalse(followup_candidate(history, answer, ["翎"]))            # 判过的不再判
        self.assertAlmostEqual(wake_delay(history, [answer], talk_value=0.2, names=["翎"], now=T + 30), 8.0)
        more = msg(36, "boss", "那张", to_ling=True)
        self.assertAlmostEqual(wake_delay(history + [more], [answer, more], talk_value=0.2, names=["翎"], now=T + 36), 6.0)
        bystander = msg(30, "other", "我也要")             # 没跟她来回过的旁人：不判断，规则不变
        self.assertFalse(followup_candidate([ask, reply, bystander], bystander, ["翎"]))
        self.assertAlmostEqual(wake_delay([ask, reply, bystander], [bystander], talk_value=0.2, names=["翎"], now=T + 30), 60.0)

    def test_interjecting_means_nobody_is_talking_to_her(self):
        """管理员 11-08：没人找她时开口要过门槛，提醒只加在这种轮次。"""
        from ling_core.schedule import interjecting
        mine = msg(0, "self", "说过的话", is_self=True)
        chat = msg(10, "a", "今晚开黑吗")
        self.assertTrue(interjecting([mine, chat], [chat], ["翎"]))
        self.assertFalse(interjecting([mine, chat], [], ["翎"]))
        for m in (msg(11, "a", "在吗", at_self=True), msg(12, "a", "这个怎么说", reply_to="0"),
                  msg(13, "a", "翎怎么看"), msg(14, "a", "你觉得呢翎"), msg(15, "a", "然后呢", to_ling=True)):
            self.assertFalse(interjecting([mine, chat, m], [chat, m], ["翎"]), m.text)

    def test_leaving_the_conversation_is_judged_not_timed(self):
        """管理员 11-07：不按固定 5 分钟；判过一次「不是」就算退出，直到再来找她。找别人的直接不算。"""
        from ling_core.schedule import followup_candidate
        ask = msg(0, "boss", "翎帮我查下", at_self=True)
        reply = msg(10, "self", "查到了", is_self=True, source_msg_id="0")
        other_msg = msg(20, "friend", "今晚开黑吗")
        to_friend = msg(30, "boss", "来", reply_to="20")
        at_friend = msg(31, "boss", "@friend 几点", mentions=["friend"])
        history = [ask, reply, other_msg, to_friend, at_friend]
        self.assertFalse(followup_candidate(history, to_friend, ["翎"]))
        self.assertFalse(followup_candidate(history, at_friend, ["翎"]))
        moved_on = msg(40, "boss", "我先打游戏了", to_ling=False)
        after = msg(50, "boss", "对了")
        self.assertFalse(followup_candidate(history + [moved_on, after], after, ["翎"]))   # 已退出
        back = msg(60, "boss", "翎你在吗", at_self=True)
        again = msg(70, "self", "在", is_self=True, source_msg_id="60")
        next_one = msg(80, "boss", "帮我看个图")
        self.assertTrue(followup_candidate(history + [moved_on, after, back, again, next_one], next_one, ["翎"]))  # 再来找她就重新算
        late = msg(10 + 16 * 60, "boss", "还在吗")
        self.assertFalse(followup_candidate([ask, reply, late], late, ["翎"]))   # 15 分钟没来回就不判断了


class OutputTests(unittest.TestCase):
    def test_render_separates_quote_author_from_new_message(self):
        original = msg(0, "a", text="原话")
        reply = msg(10, "b", text="我不同意", reply_to="0")
        out = prompt.render([original, reply], new_from=T + 1)
        self.assertIn("[引用 #0 a：原话]", out)
        self.assertIn("b(b) 回复#0：我不同意", out)
        reply.quote_text, reply.quote_name = "组件保留的原文", "a"
        self.assertIn("a：组件保留的原文", prompt.render([reply], T))
        reply.quote_text = ""
        self.assertIn("原文不可用", prompt.render([reply], T))

    def test_prompt_reports_mode_and_real_capabilities(self):
        text = prompt.system_prompt("人设", group_name="测试", reason="有人说话", extra=[], shadow=True, model="test-model")
        self.assertIn("影子运行", text)
        self.assertIn("大家没看到", text)
        self.assertIn("test-model", text)
        self.assertIn("没有服务器命令行", text)
        self.assertIn("正式运行", prompt.system_prompt("人设", group_name="测试", reason="", extra=[]))
        self.assertNotIn("管理员的 QQ", text)
        self.assertIn("管理员的 QQ 是 111", prompt.system_prompt("人设", group_name="测试", reason="", extra=[], owners=["111"]))

    def test_prompt_time_has_explicit_utc_offset(self):
        now = datetime(2026, 10, 28, 0, 30, tzinfo=timezone(timedelta(hours=-7)))
        with patch("ling_core.prompt.datetime") as clock:
            clock.now.return_value = now
            text = prompt.system_prompt("人设", group_name="测试", reason="", extra=[])
        local = now.astimezone()
        self.assertIn(local.strftime("%Y-%m-%d %H:%M"), text)
        self.assertIn(local.strftime("UTC%z"), text)

    def test_render_distinguishes_messages_across_midnight(self):
        before, after = msg(0), msg(1)
        before.time = datetime(2026, 10, 27, 23, 59).timestamp()
        after.time = datetime(2026, 10, 28, 0, 1).timestamp()
        text = prompt.render([before, after], new_from=after.time)
        self.assertIn("[10-27 23:59:00 2分钟前]", text)
        self.assertIn("[00:01:00 刚刚]", text)

    def test_dash_becomes_comma_outside_quotes_code_and_links(self):
        # 11-05 查过的 AI 味标记之一，管理员 11-07 定不许发出去。
        lines = list(output.chat_lines("这张留在群里——不方便共用\n原文“甲——乙”，`a——b`，见 https://example.org/a——b\n末尾——\n好。——然后呢"))
        self.assertEqual(lines, ["这张留在群里，不方便共用", "原文“甲——乙”，`a——b`，见 https://example.org/a——b", "末尾", "好。然后呢"])

    def test_semicolons_split_prose_but_preserve_target_and_literals(self):
        raw = '[回 m1 @] 名字对了；日期错了;我查一下。\n原文“甲；乙”；见 https://example.org/a;b\n`x(); y()`；两次调用\n```py\nx(); y()\n```'
        tags = set()
        self.assertEqual(output.parse(raw, {"123"}, aliases={"m1":"123"}, mention_segments=tags),
                         [("123", ["名字对了", "日期错了", "我查一下。", "原文“甲；乙”", "见 https://example.org/a;b",
                                   "`x(); y()`", "两次调用", "```py", "x(); y()", "```"])])
        self.assertEqual(tags, {0})

    def test_parse(self):
        self.assertEqual(output.parse("[回 123]\n第一句\n\n第二句", {"123"}), [("123", ["第一句", "第二句"])])
        self.assertEqual(output.parse("[回 123] 第一句\n第二句", {"123"}), [("123", ["第一句", "第二句"])])
        self.assertEqual(output.parse("[不说]"), [])
        self.assertEqual(output.parse(""), [])
        lines = [f"第{i}点" for i in range(12)]                           # 不设条数上限
        self.assertEqual(output.parse("\n".join(lines)), [("", lines)])

    def test_parse_several_replies_and_fake_media(self):
        """P4：一轮分别回几个人；模型自己编的图标记丢掉，真的留着。"""
        text = "先泛泛说一句\n[回 1] 回第一个\n[回 2]\n回第二个\n[图 已提交，画好会发]\n[图 draw:abc]"
        self.assertEqual(output.parse(text, {"1", "2"}), [("", ["先泛泛说一句"]), ("1", ["回第一个"]), ("2", ["回第二个", "[图 draw:abc]"])])

    def test_explicit_mentions_collect_message_targets_without_changing_segments(self):
        text = "[回 1 @] 回第一个\n[回 2] 普通回应\n[回 #3 @]\n[图 draw:abc]"
        targets = set()
        expected = [("1", ["回第一个"]), ("2", ["普通回应"]), ("3", ["[图 draw:abc]"])]
        self.assertEqual(output.parse(text, {"1", "2", "3"}, mention_segments=targets), expected)
        self.assertEqual(targets, {0, 2})
        self.assertEqual(output.parse(text, {"1", "2", "3"}), expected)

    def test_invalid_and_silent_mention_requests_do_not_collect_targets(self):
        text = "[回 1 @][不说]\n[回 1]普通回应\n[回 999 @]未知目标正文\n[回 群友 @]占位正文"
        targets = set()
        self.assertEqual(output.parse(text, {"1", "群友"}, mention_segments=targets), [
            ("1", ["普通回应"]), ("", ["未知目标正文"]), ("", ["占位正文"])])
        self.assertEqual(targets, set())

    def test_mention_belongs_to_its_segment_not_every_reply_to_same_message(self):
        marked = set()
        parsed = output.parse("[回 1] 普通段\n[回 1 @] 点名段\n[回 2 @] [不说]", {"1", "2"}, mention_segments=marked)
        self.assertEqual(parsed, [("1", ["普通段"]), ("1", ["点名段"])])
        self.assertEqual(marked, {1})

    def test_invalid_reference_keeps_text_without_inheriting_previous_target(self):
        text = "[回 1] 已知\n[回 999] 未知编号的正文\n[回 群友消息]\n占位符后面的正文\n[回 #2] 有效引用"
        self.assertEqual(output.parse(text, {"1", "2"}), [
            ("1", ["已知"]), ("", ["未知编号的正文"]), ("", ["占位符后面的正文"]), ("2", ["有效引用"])])
        self.assertEqual(output.parse("[回 913035753] 正文"), [("", ["正文"])])
        self.assertEqual(output.parse("[回 群友消息]"), [])

    def test_normal_bracketed_and_inline_text_is_not_a_reference_command(self):
        text = '[回复消息]这不是引用指令\n他说“[回 1]”是什么意思\n`[回 1]`是格式示意'
        self.assertEqual(output.parse(text, {"1"}), [("", text.splitlines())])

    def test_invalid_media_marker_keeps_text(self):
        cases = {
            "[图]": "", "[图] 正文": "正文",
            "[图已生成] 正文": "正文", "[图 已提交，画好会发]正文": "正文",
            "[图 已提交，画好会发]": "", "[图已生成][图 已提交] 正文": "正文",
            "[图表] 数据如下": "[图表] 数据如下", "[图书馆] 今天闭馆": "[图书馆] 今天闭馆",
            "他说[图已生成]是什么意思": "他说[图已生成]是什么意思",
            "`[图 draw:abc]`是格式示意": "`[图 draw:abc]`是格式示意",
            "[图 未闭合的文字": "[图 未闭合的文字",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(output.parse(text), [("", [expected])] if expected else [])

    def test_media_and_text_stay_in_the_same_reply_segment(self):
        self.assertEqual(output.parse("[回 1] [图已生成] 正文", {"1"}), [("1", ["正文"])])
        self.assertEqual(output.parse("[回 1] [图 draw:abc] 正文", {"1"}),
                         [("1", ["[图 draw:abc]", "正文"])])
        self.assertEqual(output.parse("[图已生成][图 draw:abc] 正文"), [("", ["[图 draw:abc]", "正文"])])

    def test_quote_only_when_target_is_buried(self):
        """10-28：少插引用，隔五条他人消息再显示；她自己的话不计数。"""
        msgs = [msg(i * 10) for i in range(5)] + [msg(45, "self", is_self=True)]
        self.assertFalse(output.needs_quote(msgs, "0"))                 # 四条他人消息加自己的话
        msgs.append(msg(50, "b"))
        self.assertTrue(output.needs_quote(msgs, "0"))                  # 后面别人已经说了五条
        self.assertFalse(output.needs_quote(msgs, "10"))                # 四条他人消息，不用引用
        self.assertFalse(output.needs_quote(msgs, ""))
        self.assertTrue(output.needs_quote(msgs, "999"))                 # 太早、不在记录里

    def test_render_marks_new_and_hides_own_ids(self):
        msgs = [msg(0, text="旧"), msg(10, "self", is_self=True, text="我说的"), msg(20, text="新")]
        out = prompt.render(msgs, new_from=T + 5)
        self.assertLess(out.index("我说的"), out.index("下面是你上次看过之后新收到的消息"))
        self.assertNotIn("#10", out)

    def test_forward_history_is_separate_and_excluded_from_memory_input(self):
        message = msg(0, "转发者", text="看看这段[分享合并转发，历史内容附后]",
                      forward_text="合并转发开始\n【历史作者：另一个人】我喜欢爵士\n合并转发结束",
                      forward_images=["https://image/forward"])
        rendered = prompt.render([message], T)
        self.assertIn("转发者(转发者)：看看这段", rendered)
        self.assertIn("历史作者：另一个人", rendered)
        self.assertNotIn("我喜欢爵士", prompt.render([message], T, include_forwards=False))
        self.assertEqual(message.images, [])
        with tempfile.TemporaryDirectory() as tmp:
            store = Transcript(Path(tmp) / "forward.db")
            try:
                store.add(message)
                store.cache.clear()
                restored = store.recent("g")[0]
                self.assertEqual(restored.forward_text, message.forward_text)
                self.assertEqual(restored.forward_images, message.forward_images)
            finally:
                store.db.close()


class TranscriptTests(unittest.TestCase):
    def test_shadow_does_not_change_history_or_partner_timing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Transcript(Path(tmp) / "t.db")
            try:
                store.add(msg(0, "a"))
                store.add(msg(600, "self", is_self=True, shadow=True, reply_to="0"))
                store.add(msg(625, "b"))
                history = store.recent("g")
                self.assertEqual(len(history), 2)
                self.assertIsNone(store.find("g", "600"))
                self.assertEqual(store.db.execute("select count(*) from msgs").fetchone()[0], 2)
                self.assertEqual(wake_delay(history, history[-1:], talk_value=.2, names=[], now=T + 630), 2495)
            finally:
                store.db.close()

    def test_legacy_shadow_is_filtered_before_limit_and_left_in_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Transcript(Path(tmp) / "t.db")
            try:
                records = [msg(0, "a")] + [msg(i, "self", is_self=True, shadow=True) for i in range(1, 306)]
                store.db.executemany("insert into msgs values (?,?,?,?)",
                                     [(m.chat, m.msg_id, m.time, store._dump(m)) for m in records])
                store.db.commit()
                self.assertEqual([m.text for m in store.recent("g")], ["hi"])
                self.assertEqual(store.db.execute("select count(*) from msgs").fetchone()[0], 306)
            finally:
                store.db.close()


if __name__ == "__main__":
    unittest.main()
