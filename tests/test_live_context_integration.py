"""Live _run input updates, exercised with a fake runner in a clean host subprocess."""
import os
import subprocess
import sys
import unittest
from pathlib import Path


class IsolatedLiveContextTests(unittest.TestCase):
    def test_live_context_orchestration_in_clean_subprocess(self):
        env = os.environ.copy()
        env["LING_LIVE_CONTEXT_INTEGRATION_CHILD"] = "1"
        result = subprocess.run([sys.executable, str(Path(__file__).resolve())],
                                cwd=Path(__file__).resolve().parents[1], env=env,
                                capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 39 tests", result.stderr)


if os.environ.get("LING_LIVE_CONTEXT_INTEGRATION_CHILD"):
    import asyncio
    import tempfile
    import time
    from contextvars import ContextVar
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock, Mock, patch

    repo = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo / "plugins"))
    from astrbot.core.agent.message import ImageURLPart, TextPart
    from ling_core import main, turnlog
    from ling_core.transcript import Msg, Transcript

    IMG_A = "data:image/png;base64,YQ=="
    IMG_B = "data:image/png;base64,Yg=="

    class LiveContextTests(unittest.IsolatedAsyncioTestCase):
        async def asyncSetUp(self):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            self.db = Transcript(Path(tmp.name) / "transcript.db")
            self.turns = turnlog.TurnLog(Path(tmp.name) / "turns.db")
            self.addCleanup(self.db.db.close)
            self.addCleanup(self.turns.db.close)
            self.chat_id = "qqbot:GroupMessage:G_LIVE"
            main.platform._groups["g1"] = "G_LIVE"
            self.addCleanup(main.platform._groups.pop, "g1", None)
            self.clock = time.time()
            self.bot = main.Main.__new__(main.Main)
            self.bot.tasks = set()
            self.bot.cfg = {"shadow": True, "shadow_groups": ["g1"], "official": {"platform_id": "qqbot"}}
            self.bot.transcript, self.bot.turns = self.db, self.turns
            self.bot._persona = AsyncMock(return_value="测试人格")
            self.bot._provider_id = AsyncMock(return_value="test-provider")
            self.bot._tools = Mock(return_value=None)
            self.chat = main.Chat()
            self.chat.event = NS(unified_msg_origin=self.chat_id)
            self.chat.seen_until = self.clock - 10
            self.runtime = NS(data_dir=Path("unused"), context_blocks=[], media={}, log_shadow=Mock(),
                              send=AsyncMock(return_value=True),
                              request_messages=ContextVar("live_requests", default=frozenset()))
            self.bot.context = NS()
            for p in (patch.object(main, "runtime", self.runtime),
                      patch.object(main.time, "time", side_effect=lambda: self.clock)):
                p.start()
                self.addCleanup(p.stop)

        @staticmethod
        def response(text="[不说]"):
            return NS(role="assistant", completion_text=text, reasoning_content="fake reasoning")

        def message(self, mid, offset, *, chat=None, author="70001", reply_to="", text="新消息", images=None):
            m = Msg(chat or self.chat_id, mid, self.clock + offset, author, "作者" + author, text,
                    reply_to=reply_to, images=images or [], spoken_text=text)
            self.db.add(m)
            return m

        async def run_turn(self, agent, reason="群里刚有了新消息。"):
            with patch.object(main.agent_loop, "run", agent):
                await self.bot._run(self.chat_id, self.chat, reason)
            return self.turns.page(self.chat_id, self.clock + 100, 1)[0]

        async def test_reviewed_bot_reply_and_reference_use_summary_without_editing_transcript(self):
            from ling_core import prompt
            old = Msg(self.chat_id, "self-old", self.clock-4, "bot", "翎", "旧样例的原话", is_self=True)
            self.db.add(old)
            self.message("quote",-1, text="为什么这么说？", reply_to=old.msg_id)
            data = {self.chat_id: {"message": {old.msg_id: {"summary": "翎曾经认错图片来源。"}}}}
            with patch.object(prompt, "_reviews", data):
                row = await self.run_turn(AsyncMock(return_value=(self.response(), [])))
                self.assertNotIn(old.text, row["input"])
                self.assertIn("旧回复核对摘要", row["input"])
                self.assertIn("翎的旧回复。核对摘要", row["input"])
                self.assertEqual(self.db.find(self.chat_id,old.msg_id).text, "旧样例的原话")
                old.chat = "other"
                self.assertIn(old.text, prompt.render([old], 0))

        async def test_later_duplicate_does_not_replace_recorded_reply_source(self):
            first = self.message("original", -20, author="A", text="同文图", images=[IMG_A])
            self.db.add(Msg(self.chat_id, "myline", self.clock - 16, "bot", "翎", "画上是只猫",
                            is_self=True, source_msg_id=first.msg_id))
            self.message("copy", -14, author="B", text="同文图", images=[IMG_A])
            self.message("ask", -1, text="你刚才看的是谁发的图？")
            agent = AsyncMock(return_value=(self.response(), []))
            await self.run_turn(agent)
            text = agent.call_args.kwargs["prompt"]
            self.assertIn("当时对应作者A的消息 #m1", text)
            self.assertNotIn("当时对应作者B", text)

        def busy_agent(self, draft):
            calls = []
            async def agent(**kw):
                calls.append(1)
                self.clock += 1
                self.message(f"later{len(calls)}", 0.5, text="别的话题")
                return self.response(draft), []
            return agent, calls

        async def test_reply_to_someone_who_called_her_survives_a_busy_chat(self):
            asked = self.message("ask", -2, text="@翎 写个短剧剧情")
            asked.at_self = True
            self.db.save(asked)
            agent, calls = self.busy_agent("[回 m1] 写好的短剧")
            row = await self.run_turn(agent)
            self.assertEqual(len(calls), 2)
            self.assertFalse(row["deferred"])
            self.assertEqual(row["segments"], [["ask", ["写好的短剧"]]])
            self.assertTrue(self.chat.dirty)

        async def test_interjection_is_still_dropped_when_the_chat_moves_on(self):
            self.message("chat", -2, text="大家随便聊")
            agent, calls = self.busy_agent("随口一句")
            row = await self.run_turn(agent)
            self.assertEqual(len(calls), 2)
            self.assertTrue(row["deferred"])
            self.assertEqual(row["segments"], [])

        async def test_offered_image_excludes_unselected_competing_picture(self):
            a = self.message("earlier",-3,text="第一张的独有字样",images=[IMG_A])
            b = self.message("chosen",-1,text="第二张的独有字样",images=[IMG_B])
            for item in (a,b):
                item.meme_image = True
                item.spoken_text = ""
            b.meme_offer = True
            row = await self.run_turn(AsyncMock(return_value=(self.response("无目标短评"), [])))
            self.assertNotIn("第一张的独有字样",row["input"])
            self.assertIn("第二张的独有字样",row["input"])
            self.assertEqual([i["message_id"] for i in row["image_inputs"]], ["chosen"])
            self.assertTrue(row["explicit_target_required"])
            self.assertEqual(row["segments"], [])

        async def test_tool_batch_adds_new_message_stable_alias_scope_and_no_other_chat(self):
            self.message("old", -8, text="此前上下文")
            self.message("first", -1, text="初始问题")
            self.chat.seen_until = self.clock - 5
            other = "napcat:GroupMessage:g2"
            self.db.add(Msg(other, "foreign", self.clock + 1, "other", "他群", "不应串入"))
            seen = {}

            async def run(**kw):
                seen["initial_scope"] = self.runtime.request_messages.get()
                self.clock += 1
                self.message("later", 0, text="工具期间的新问题")
                self.db.add(Msg(other, "foreign2", self.clock, "other", "他群", "另一群新消息"))
                ctx = NS(messages=[])
                await kw["on_tool_round"](ctx)
                args = {"request_msg_id": "m3"}
                await kw["hooks"].on_tool_start(None, NS(name="fake"), args)
                seen["tool_scope"] = self.runtime.request_messages.get()
                seen["resolved"] = args["request_msg_id"]
                seen["messages"] = ctx.messages
                return self.response(), []

            record = await self.run_turn(run)
            self.assertEqual(seen["initial_scope"], frozenset({"first"}))
            self.assertEqual(seen["tool_scope"], frozenset({"first", "later"}))
            self.assertEqual(record["message_aliases"], {"m1": "old", "m2": "first", "m3": "later"})
            self.assertEqual(seen["resolved"], "later")
            self.assertIn("工具期间的新问题", seen["messages"][-1].content[0].text)
            self.assertNotIn("另一群新消息", record["input"])
            self.assertEqual(self.runtime.request_messages.get(), frozenset())

        async def run_progress(self, *, fail=False, shadow=False, bystander=False):
            from ling_core.tools import progress
            self.bot.cfg["shadow_groups"] = ["g1"] if shadow else []
            self.message("ask", 0, text="请帮我核对两份资料并说明差异")
            self.runtime.cfg = self.bot.cfg
            self.runtime.transcript = self.db
            self.runtime.chat_of = lambda _: self.chat_id
            sent = []
            async def send(chat, parts, text, reply_to="", *, source_msg_id="", mention_id="", metrics=None, still_needed=None):
                self.assertEqual(chat, self.chat_id)
                sent.append(text)
                metrics.append({"ok": True, "ack_at": self.clock + len(sent)})
                return True
            self.runtime.send = send
            async def agent(**kw):
                tool = progress.ProgressTool()
                with patch.object(progress, "runtime", self.runtime):
                    self.assertIn("没有", await tool.call(None, "foreign", "串群", [20,40]))
                    await tool.call(None, "ask", "我看一下两份资料。", [20,40])
                    await tool.call(None, "ask", "重复计划", [20,40])
                self.assertEqual(sent, [] if shadow else ["我看一下两份资料。"])
                if bystander:
                    self.clock += 1
                    self.message("other", 0, author="another", text="无关的闲聊")
                    ctx = NS(messages=[])
                    await kw["on_tool_round"](ctx)
                    self.assertEqual(len(ctx.messages), 1)
                    self.assertIn("内部计时", ctx.messages[0].content[0].text)
                    self.assertNotIn("无关的闲聊", ctx.messages[0].content[0].text)
                if fail:
                    raise RuntimeError("synthetic failure")
                return self.response("[回 m1] 两份资料标的是不同年份。"), []
            row = await self.run_turn(agent)
            return row, sent

        async def test_progress_precedes_result_in_one_turn(self):
            row, sent = await self.run_progress(bystander=True)
            self.assertNotIn("other", row["initial_new_message_ids"])
            self.assertLess(row["seen_until"], self.db.find(self.chat_id, "other").time)
            self.assertEqual(sent, ["我看一下两份资料。", "两份资料标的是不同年份"])
            self.assertEqual(row["progress"]["sent"], sent[:1])
            self.assertEqual(row["delivery"]["progress_request_count"], 1)
            self.assertEqual(row["progress"]["estimates"][0]["decision"], "send")
            self.assertEqual(len(row["delivery"]["requests"]), 2)

        async def test_progress_closes_on_model_failure(self):
            # 管理员 11-08：不替她发写死的句子，叫醒她一次自己交代。
            with patch.object(self.bot, "wake") as wake:
                row, sent = await self.run_progress(fail=True)
            self.assertEqual(len(sent), 1)
            self.assertEqual(row["error"], "RuntimeError")
            self.assertIn("人家还在等着回音", wake.call_args.args[1])
            self.assertIn("出了点小差错", wake.call_args.args[1])

        async def test_shadow_progress_never_sends(self):
            row, sent = await self.run_progress(shadow=True)
            self.assertEqual(sent, [])
            self.assertEqual(row["progress"]["sent"], [])
            self.assertTrue(row["progress"]["estimates"])
            self.assertTrue(row["segments"])

        async def test_meme_only_batch_stays_context_and_later_question_is_answered(self):
            self.message("meme",-3,text="鼓掌猫").meme_image=True
            self.db.find(self.chat_id,"meme").spoken_text=""
            self.message("laugh",-2,text="哈哈哈")
            agent=AsyncMock(return_value=(self.response("[回 m3] 出处还不清楚。"),[]))
            with patch.object(main.agent_loop,"run",agent):
                await self.bot._run(self.chat_id,self.chat,"群里刚有了新消息。")
            agent.assert_not_awaited()
            self.message("ask",0,text="刚才那只猫是哪来的？",reply_to="meme")
            row=await self.run_turn(agent)
            self.assertEqual(row["initial_new_message_ids"],["ask"])
            self.assertIn("鼓掌猫",row["input"])
            self.assertEqual(row["segments"],[["ask",["出处还不清楚。"]]])

        async def test_question_after_unquoted_meme_still_gets_the_pixels(self):
            image=self.message("photo",-1,text="[图片：猫]", images=[IMG_A])
            image.spoken_text="";image.meme_image=True
            self.message("q",0,text="这张图里的猫在做什么？")
            row=await self.run_turn(AsyncMock(return_value=(self.response("[回 m2] 在鼓掌。"),[])))
            self.assertEqual(row["initial_new_message_ids"],["q"])
            self.assertTrue(any(v["message_id"]=="photo" and v["status"]=="available" for v in row["image_inputs"]))

        async def test_added_requester_picture_reestimates_while_rethinking(self):
            from ling_core.tools import progress
            self.bot.cfg["shadow_groups"]=[]
            self.bot.cfg["progress_threshold_seconds"]=5
            self.message("ask",0,text="查资料")
            self.runtime.cfg=self.bot.cfg
            self.runtime.transcript=self.db
            self.runtime.chat_of=lambda _:self.chat_id
            notified=asyncio.Event()
            delivered=[]
            async def send(_,parts,text,**kw):
                delivered.append(text)
                if len(delivered)==1:notified.set()
                return True
            self.runtime.send=send
            self.bot.context.llm_generate=AsyncMock(return_value=self.response('{"remaining":[12,25],"plan":"我把补图也核一下。"}'))
            calls=0
            async def agent(**kw):
                nonlocal calls
                calls+=1
                if calls==1:
                    with patch.object(progress,"runtime",self.runtime):
                        await progress.progress_tool.call(None,"ask","我看看。",[1,2])
                    self.clock+=6
                    self.message("photo",0,images=[IMG_A])
                    return self.response("旧草稿"),[]
                await asyncio.wait_for(notified.wait(),2)
                return self.response("[回 m1] 核对完成。"),[]
            with patch.object(progress,"runtime",self.runtime):
                row=await self.run_turn(agent)
            self.assertEqual([p["kind"] for p in row["progress"]["estimates"]],["analysis","rethink"])
            self.assertEqual(row["progress"]["refreshes"][0]["source_ids"],["photo"])
            self.assertEqual(delivered,["我把补图也核一下。","核对完成"])

        async def test_ambiguous_ai_praise_cannot_prove_gif_method(self):
            self.message("old", -12, text="打算去白川乡")
            self.message("gif", -3, images=[IMG_A], text="")
            self.message("praise", -2, text="这ai神了")
            self.message("another", -1, text="真的很像群友了")
            self.bot.context.llm_generate = AsyncMock()
            row = await self.run_turn(AsyncMock(return_value=(
                self.response("这AI把静图跑成动图，尾巴摆得居然不违和"), [])))
            self.bot.context.llm_generate.assert_not_awaited()
            self.assertEqual(row["segments"], [])
            self.assertEqual(row["grounding_checks"][0]["review_raw"], [False])

        async def test_ambiguous_ai_does_not_claim_praise_for_self(self):
            self.message("praise", -1, text="这AI神了")
            self.bot.context.llm_generate = AsyncMock(return_value=self.response("[false,true]"))
            row = await self.run_turn(AsyncMock(return_value=(
                self.response("谢谢夸我。你说的是哪个？"), [])))
            self.assertEqual(row["segments"], [["", ["你说的是哪个？"]]])
            self.assertIn("这AI神了", self.bot.context.llm_generate.await_args.kwargs["prompt"])

        async def test_ai_method_can_be_attributed_to_explicit_source(self):
            self.message("original", -3, text="我用可灵把静图做成这张动图", images=[IMG_A])
            self.message("comment", -1, text="这AI神了", reply_to="original")
            self.bot.context.llm_generate = AsyncMock(return_value=self.response("[true]"))
            draft = "按你说的，这是用可灵把静图做成的动图。"
            row = await self.run_turn(AsyncMock(return_value=(self.response(draft), [])))
            self.assertEqual(row["segments"], [["", [draft]]])
            self.assertEqual(row["grounding_checks"][0]["review_raw"], [True])
            self.assertIn("我用可灵", self.bot.context.llm_generate.await_args.kwargs["prompt"])

        async def test_support_review_strips_recap_without_dropping_other_reply(self):
            self.message("other", -4, author="other", text="开会是几点？")
            self.message("shift", -3, text="下班以后根本没时间练琴了")
            self.message("rest", -1, text="回家只想休息")
            self.bot.context.llm_generate = AsyncMock(return_value=self.response('{"comfort":[true],"keep":[false,false,true]}'))
            draft = "[回 m1] 三点开会。\n[回 m3] 下班没时间练琴，回家只想休息，歇一歇也没关系。"
            row = await self.run_turn(AsyncMock(return_value=(self.response(draft), [])))
            self.assertEqual(row["segments"], [["other", ["三点开会。"]], ["rest", ["歇一歇也没关系。"]]])
            self.assertEqual(row["grounding_checks"][0]["kind"], "comfort_recap")

        async def test_failed_comfort_review_preserves_draft_without_guessing_scope(self):
            self.message("ask", -1, text="很烦，明早就开会，材料还没交，怎么办？")
            self.bot.context.llm_generate = AsyncMock(return_value=self.response("invalid"))
            draft = "明早就开会，材料还没交，先把手上的资料发给主持人。"
            row = await self.run_turn(AsyncMock(return_value=(self.response(draft), [])))
            self.assertEqual(row["segments"], [["", [draft]]])
            self.assertEqual(row["grounding_checks"][0]["error_type"], "JSONDecodeError")

        async def test_rephrased_empathy_is_removed_only_after_scope_confirmation(self):
            self.message("event", -2, text="忙了一整晚帮社团排节目")
            self.message("emotion", -1, text="心里有点堵，我就吐个槽")
            self.bot.context.llm_generate = AsyncMock(return_value=self.response('{"comfort":[true],"keep":[false,true]}'))
            draft = "忙一晚还被这么讲，太委屈了。"
            row = await self.run_turn(AsyncMock(return_value=(self.response(draft), [])))
            self.assertEqual(row["segments"], [["", ["太委屈了。"]]])
            self.bot.context.llm_generate.assert_awaited_once()

        async def test_1650_anime_conversation_preserves_every_word(self):
            self.message("1", -6, text="我真的笑吐了")
            self.message("2", -5, text="寒蝉里面的封面女主")
            self.message("3", -4, text="特别讨厌被骗")
            self.message("4", -3, text="她的名台词是USODA")
            self.message("5", -2, text="见下")
            self.bot.context.llm_generate = AsyncMock()
            draft = "[回 m4] 礼奈那句嘘だ喊得又急又准，笑场很正常\n不过她讨厌被骗，后果也跟着那把柴刀一起来了"
            row = await self.run_turn(AsyncMock(return_value=(self.response(draft), [])))
            self.assertEqual(row["segments"], [["4", ["礼奈那句嘘だ喊得又急又准，笑场很正常",
                                                        "不过她讨厌被骗，后果也跟着那把柴刀一起来了"]]])
            self.bot.context.llm_generate.assert_not_awaited()
            self.assertEqual(row["grounding_checks"], [])

        async def test_personal_sadness_is_checked_from_the_speakers_words(self):
            self.message("ask", -1, text="今天挺失落的，准备很久的提案没通过")
            self.bot.context.llm_generate = AsyncMock(return_value=self.response(
                '{"comfort":[true],"keep":[false,true]}'))
            draft = "提案没通过，抱抱你。"
            row = await self.run_turn(AsyncMock(return_value=(self.response(draft), [])))
            self.assertEqual(row["segments"], [["", ["抱抱你。"]]])
            self.assertEqual(row["grounding_checks"][0]["scope_result"], [True])

        async def test_character_distress_does_not_authorize_cutting_chat(self):
            self.message("ask", -1, text="女主被误会时好委屈，这段剧情很正常")
            self.bot.context.llm_generate = AsyncMock(return_value=self.response('{"comfort":[false],"keep":[false,false]}'))
            draft = "她被误会时委屈，后面剧情才有转折。"
            row = await self.run_turn(AsyncMock(return_value=(self.response(draft), [])))
            self.assertEqual(row["segments"], [["", [draft]]])
            self.assertEqual(row["grounding_checks"][0]["scope_result"], [False])

        async def test_mixed_speakers_distress_and_normal_chat_are_separate(self):
            self.message("vent", -2, author="A", text="加班好累，心里很堵")
            self.message("anime", -1, author="B", text="女主压力太大崩溃了")
            self.bot.context.llm_generate = AsyncMock(return_value=self.response(
                '{"comfort":[true,false],"keep":[false,true,false,false]}'))
            draft = "[回 m1] 加班好累，歇一歇吧。\n[回 m2] 她崩溃了，剧情接着推进。"
            row = await self.run_turn(AsyncMock(return_value=(self.response(draft), [])))
            self.assertEqual(row["segments"], [["vent", ["歇一歇吧。"]], ["anime", ["她崩溃了，剧情接着推进。"]]])

        async def test_polite_technical_request_does_not_trigger_comfort_review(self):
            self.message("ask", -1, text="麻烦你讲讲这个函数怎么处理空字符串？")
            self.bot.context.llm_generate = AsyncMock()
            draft = "这个函数先检查字符串是不是空的，再决定走哪一条分支。"
            row = await self.run_turn(AsyncMock(return_value=(self.response(draft), [])))
            self.assertEqual(row["segments"], [["", [draft]]])
            self.bot.context.llm_generate.assert_not_awaited()

        async def test_requested_summary_is_preserved_even_when_speaker_is_upset(self):
            self.message("fact", -2, text="我交了初稿，今天很烦")
            self.message("request", -1, text="帮我把刚才的话概括一下")
            self.bot.context.llm_generate = AsyncMock()
            draft = "你交了初稿，今天心情很烦。"
            row = await self.run_turn(AsyncMock(return_value=(self.response(draft), [])))
            self.assertEqual(row["segments"], [["", [draft]]])
            self.bot.context.llm_generate.assert_not_awaited()

        async def test_comfort_review_strips_trailing_comma_without_adding_period_and_retries_is_one(self):
            from ling_core import grounding
            self.assertIn("剧透", grounding._COMFORT_RULE)
            self.message("vent", -1, text="很烦，感觉我被剧透完了")
            self.bot.context.llm_generate = AsyncMock(return_value=self.response('{"comfort":[true],"keep":[true,false]}'))
            draft = "这些做吐槽的能不能先打个警报，看正片的人真的防不胜防"
            row = await self.run_turn(AsyncMock(return_value=(self.response(draft), [])))
            self.assertEqual(row["segments"], [["", ["这些做吐槽的能不能先打个警报"]]])
            self.assertEqual(self.bot.context.llm_generate.call_args.kwargs["request_max_retries"], 1)

        async def test_risk_evidence_must_support_each_sentence(self):
            from ling_core import grounding
            text = "[回 m1] 样本中风险降低50%。其他人也少一大半风险。仍要检查登录态。"
            evidence = ["本组从10例降到5例，样本量相同。"]
            generate = AsyncMock(return_value=self.response("[true,false]"))
            checked, audit = await grounding.check_risk(text, evidence, generate)
            self.assertEqual(checked, "[回 m1] 样本中风险降低50%。仍要检查登录态。")
            self.assertEqual(audit["review_raw"], [True, False])
            generate.return_value = self.response("invalid")
            checked, audit = await grounding.check_risk(text, evidence, generate)
            self.assertEqual(checked, "[回 m1] 仍要检查登录态。")
            self.assertEqual(audit["error_type"], "JSONDecodeError")

        async def test_risk_without_a_basis_keeps_only_supported_part(self):
            self.message("ask",0,text="没在浏览器里存重要密码")
            row=await self.run_turn(AsyncMock(return_value=(self.response("[回 m1] 少一大半风险。登录态仍可能暴露。"),[])))
            self.assertEqual(row["segments"],[["ask",["登录态仍可能暴露。"]]])
            self.assertEqual(row["grounding_checks"][0]["review_raw"],[False])

        async def test_initial_boundary_uses_unread_ids_and_records_cursor(self):
            old = self.message("old", -1, text="已读的尾消息")
            self.chat.seen_until = old.time
            self.message("new", 0, text="新消息", reply_to="old")
            record = await self.run_turn(AsyncMock(return_value=(self.response(), [])))
            self.assertLess(record["input"].index("#m1 作者"), record["input"].index("【下面是你上次看过"))
            self.assertGreater(record["input"].index("#m2 作者"), record["input"].index("【下面是你上次看过"))
            self.assertIn("[引用 #m1", record["input"])
            self.assertEqual(record["seen_from"], old.time)
            self.assertEqual(record["initial_new_message_ids"], ["new"])
            self.assertEqual(record["seen_until"], self.clock)
            self.assertEqual(len(record["phase_seconds"]["agent_attempts"]), 1)

        async def test_chat_type_does_not_depend_on_group_name(self):
            for chat_id, name, expected in (("napcat:GroupMessage:g1", "", "当前群聊"),
                                             ("napcat:GroupMessage:g1", "测试群", "测试群"),
                                             ("napcat:FriendMessage:u", "", "私聊")):
                with self.subTest(chat_id=chat_id, name=name):
                    self.chat_id, self.chat.group_name = chat_id, name
                    self.chat.event = NS(unified_msg_origin=chat_id)
                    record = await self.run_turn(AsyncMock(return_value=(self.response(), [])))
                    self.assertIn(f"你正在「{expected}」", record["system_prompt"])

        async def test_tool_batch_visual_label_is_adjacent_and_source_manifest_once(self):
            self.message("first", -1, text="先看这图", images=[IMG_A])
            seen = {}

            async def run(**kw):
                seen["initial_parts"] = kw["content_parts"]
                self.clock += 1
                self.message("later", 0, text="再看一张", images=[IMG_B])
                ctx = NS(messages=[])
                await kw["on_tool_round"](ctx)
                seen["update_parts"] = ctx.messages[-1].content
                return self.response(), []

            record = await self.run_turn(run)
            initial, update = seen["initial_parts"], seen["update_parts"]
            self.assertEqual([isinstance(p, ImageURLPart) for p in initial], [False, True])
            self.assertEqual([isinstance(p, ImageURLPart) for p in update], [False, False, True])
            for label in (initial[0], update[1]):
                self.assertIsInstance(label, TextPart)
                self.assertIn('"kind": "direct"', label.text)
            self.assertEqual([x["message_id"] for x in record["image_inputs"]], ["first", "later"])
            self.assertEqual([x["source_key"] for x in record["image_inputs"]],
                             [["first", "direct", 1], ["later", "direct", 1]])
            self.assertEqual(len(seen["initial_parts"]), 2)
            self.assertEqual(len(seen["update_parts"]), 3)

        async def test_explicit_quote_includes_prior_image_with_quoted_source(self):
            self.message("old", -8, text="图里的东西", images=[IMG_A])
            self.message("new", -1, reply_to="old", text="这图是什么？")
            self.chat.seen_until = self.clock - 5
            agent = AsyncMock(return_value=(self.response(), []))
            record = await self.run_turn(agent)
            quoted = [x for x in record["image_inputs"] if x["kind"] == "quoted"]
            self.assertEqual(len(quoted), 1)
            self.assertEqual(quoted[0]["message_id"], "old")
            self.assertEqual(quoted[0]["quoted_by"], "new")
            self.assertEqual(quoted[0]["alias"], "m1")
            parts = agent.call_args.kwargs["content_parts"]
            self.assertEqual(sum(isinstance(p, ImageURLPart) for p in parts), 1)

        async def test_unquoted_question_reads_last_supplement_after_answer(self):
            from PIL import Image
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "clip.gif"
                frames = [Image.new("RGB", (10, 10), color) for color in ("red", "blue", "green")]
                frames[0].save(path, save_all=True, append_images=frames[1:], duration=100)
                self.message("still", -40, text="[图片：旧描述]", images=[IMG_A])
                self.message("clip", -20, text="[图片：补发的动图]", images=[str(path)])
                self.db.add(Msg(self.chat_id, "answer", self.clock - 15, "bot", "翎", "罩子在角色身上", is_self=True))
                self.message("ask", -1, author="other", text="hyw，你看到啥了")
                self.chat.seen_until = self.clock - 5
                agent = AsyncMock(return_value=(self.response(), []))
                row = await self.run_turn(agent)
            self.assertEqual(row["initial_new_message_ids"], ["ask"])
            self.assertEqual(row["input_updates"], [])
            self.assertEqual([(m["kind"], m["message_id"], m["requested_by"], m["part_count"])
                              for m in row["image_inputs"]], [("followup", "clip", "ask", 3)])
            self.assertEqual(sum(isinstance(p, ImageURLPart) for p in agent.call_args.kwargs["content_parts"]), 3)

        async def test_final_arrival_rethinks_with_retained_tools_and_only_delta_input(self):
            self.message("first", -1, text="首轮文本", images=[IMG_A])
            retained = [{"role": "assistant", "tool_calls": [{"id": "call-1"}], "content": None},
                        {"role": "tool", "tool_call_id": "call-1", "content": "已执行"}]
            seen = []

            async def run(**kw):
                seen.append(kw)
                if len(seen) == 1:
                    self.clock += 1
                    self.message("later", 0, text="最终草稿期间新问题", images=[IMG_B])
                    return self.response("旧草稿"), retained
                return self.response("[回 m2] 新回答"), retained

            record = await self.run_turn(run)
            self.assertEqual(len(seen), 2)
            self.assertEqual(seen[1]["contexts"], retained)
            self.assertIn("最终草稿期间新问题", seen[1]["prompt"])
            self.assertNotIn("首轮文本", seen[1]["prompt"])
            self.assertEqual(sum(isinstance(p, ImageURLPart) for p in seen[0]["content_parts"]), 1)
            self.assertEqual(sum(isinstance(p, ImageURLPart) for p in seen[1]["content_parts"]), 1)
            self.assertEqual(record["drafts"], ["旧草稿"])
            self.assertEqual(record["input_updates"][0]["stage"], "rethink")
            self.assertEqual(record["segments"], [["later", ["新回答"]]])
            self.assertEqual(record["initial_new_message_ids"], ["first"])
            self.assertEqual(record["tool_messages"], [{"tool_call_id": "call-1", "content": "已执行"}])
            self.assertEqual(record["input_updates"][0]["new_message_ids"], ["later"])
            self.assertLess(record["input_updates"][0]["seen_from"], record["input_updates"][0]["seen_until"])

        async def test_second_stale_final_defers_and_leaves_latest_message_unseen(self):
            self.message("first", -1, text="最初的问题")
            seen = []

            async def run(**kw):
                seen.append(kw)
                self.clock += 1
                late = "late1" if len(seen) == 1 else "late2"
                self.message(late, 0, text="新到" + late)
                return self.response("草稿" + late), [{"role": "tool", "content": "retained"}]

            record = await self.run_turn(run)
            self.assertEqual(len(seen), 2)
            self.assertTrue(record["deferred"])
            self.assertTrue(self.chat.dirty)
            self.assertEqual(record["segments"], [])
            self.assertEqual([m["id"] for m in record["new"]], ["first", "late1"])
            self.assertLess(self.chat.seen_until, self.db.find(self.chat_id, "late2").time)
            self.assertEqual(record["drafts"], ["草稿late1", "草稿late2"])

        async def test_error_after_tools_consumes_processed_request_without_sending(self):
            initial = self.message("first", -1, text="需要操作的请求")
            async def run(**kw):
                kw["hooks"].calls.append({"tool": "completed", "args": {}, "result": "已完成"})
                return NS(role="err", completion_text="模型后续失败", reasoning_content=""), []
            record = await self.run_turn(run)
            self.assertEqual(self.chat.seen_until, initial.time)
            self.assertEqual(record["error"], "模型后续失败")
            self.assertEqual(record["tools"][0]["result"], "已完成")
            self.assertEqual(record["segments"], [])
            self.runtime.send.assert_not_awaited()

        async def test_cancel_restores_request_scope_and_does_not_advance_seen(self):
            self.message("first", -1, text="待处理")
            before = self.chat.seen_until
            token = self.runtime.request_messages.set(frozenset({"outer"}))
            async def cancel(**kw):
                raise asyncio.CancelledError
            try:
                with self.assertRaises(asyncio.CancelledError):
                    await self.run_turn(cancel)
                self.assertEqual(self.runtime.request_messages.get(), frozenset({"outer"}))
                self.assertEqual(self.chat.seen_until, before)
            finally:
                self.runtime.request_messages.reset(token)

        async def test_delayed_receive_older_than_wall_clock_is_still_absorbed(self):
            self.message("visible", -1, text="快照尾消息")
            captured = {}

            async def run(**kw):
                async with self.chat.receiving:
                    async def receive_after_lock():
                        async with self.chat.receiving:
                            self.db.add(Msg(self.chat_id, "delayed", self.clock - .5,
                                            "70002", "延迟作者", "较早打时间戳的消息", spoken_text="较早打时间戳的消息"))
                    receive = asyncio.create_task(receive_after_lock())
                    await asyncio.sleep(0)
                    self.clock += 2
                    ctx = NS(messages=[])
                    callback = asyncio.create_task(kw["on_tool_round"](ctx))
                await receive
                await callback
                captured["update"] = ctx.messages[-1].content[0].text
                return self.response(), []

            record = await self.run_turn(run)
            self.assertIn("较早打时间戳的消息", captured["update"])
            self.assertIn("delayed", record["context_message_ids"])
            self.assertEqual(record["input_updates"][0]["new_message_ids"], ["delayed"])
            self.assertEqual(self.chat.seen_until, self.db.find(self.chat_id, "delayed").time)

        async def test_tool_callback_waits_for_receive_lock_before_snapshot(self):
            self.message("first", -1, text="初始")
            observed = {}

            async def run(**kw):
                ctx = NS(messages=[])
                async with self.chat.receiving:
                    callback = asyncio.create_task(kw["on_tool_round"](ctx))
                    await asyncio.sleep(0)
                    self.assertFalse(callback.done())
                    self.message("later", 0, text="锁内接收完的新消息")
                await callback
                observed["content"] = ctx.messages[-1].content[0].text
                return self.response(), []

            record = await self.run_turn(run)
            self.assertIn("锁内接收完的新消息", observed["content"])
            self.assertEqual(record["input_updates"][0]["new_message_ids"], ["later"])

        async def test_recognize_images_official_collect_candidate_no_attribute_error(self):
            from PIL import Image
            with tempfile.TemporaryDirectory() as img_dir:
                img_path = Path(img_dir) / "meme.png"
                Image.new("RGB", (128, 128), (255, 0, 0)).save(img_path, "PNG")
                m_untagged = Msg(self.chat_id, "img_plain", self.clock, "70001", "作者", "[图片]",
                                 images=[str(img_path)], spoken_text="")
                m_untagged.meme_image = True
                m = Msg(self.chat_id, "img_meme", self.clock, "70001", "作者", "[表情:] [图片]",
                        images=[str(img_path)], spoken_text="[表情:]")
                m.meme_image = True
                collect_mock = AsyncMock()
                with (patch.object(main.tools.remember, "store", NS(annotate=AsyncMock()), create=True),
                      patch.object(main.tools.sticker, "collect", collect_mock)):
                    await self.bot._recognize_images(m_untagged, raw={})
                    collect_mock.assert_not_awaited()
                    await self.bot._recognize_images(m, raw={})
                collect_mock.assert_awaited_once_with(m, str(img_path))

    if __name__ == "__main__":
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(LiveContextTests)
        if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
            raise SystemExit(1)
elif __name__ == "__main__":
    unittest.main(verbosity=2)
