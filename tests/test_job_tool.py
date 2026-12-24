"""长任务 ling_job：替身执行器和替身模型，临时 SQLite，不起宿主、不联网。"""
import asyncio
import base64
import importlib
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from test_draw import runtime, stubs, png
with patch.dict(sys.modules, stubs):
    job = importlib.import_module("ling_core.tools.job")
from ling_core import sandbox_io

A, B, C, D = (f"napcat:GroupMessage:{n}" for n in (1, 2, 3, 4))


class Fake:
    """替身执行器：记下每次请求，任务状态由测试直接改。"""
    def __init__(self):
        self.jobs, self.calls = {}, []

    def actions(self, name):
        return [c for c in self.calls if c["action"] == name]

    async def __call__(self, req):
        self.calls.append(req)
        action, task = req["action"], self.jobs.get(req.get("id"))
        if action == "start":
            self.jobs[req["id"]] = dict(state="running", exit_code=None, oom=False, elapsed=0, progress="", tail="", artifacts=[])
            return {"ok": True, "started": 0}
        if action == "status":
            if task is None:
                return {"state": "gone", "exit_code": None, "oom": False, "elapsed": 0, "progress": "", "tail": ""}
            return {k: task[k] for k in ("state", "exit_code", "oom", "elapsed", "progress", "tail")}
        if action == "stop":
            task["state"] = "stopped"
        if action == "collect":
            return {"tail": task["tail"], "exit_code": task["exit_code"], "oom": task["oom"], "artifacts": task["artifacts"],
                    "installed": task.get("installed", {"pip": [], "apt": [], "npm": []}), "net": task.get("net", {}), "disk_mb": 12}
        if action == "remove":
            self.jobs.pop(req["id"], None)
        return {"ok": True}


class JobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        job._lock = asyncio.Lock()
        self.config = {"shadow": False, "shadow_groups": [], "platform_id": "napcat", "provider_id": "main",
                       "sandbox": {"job_enabled": True, "max_download_mb": 1}}
        self.message = NS(is_self=False, mentions=[], at_self=False)
        self.fake = Fake()
        self.llm = AsyncMock(return_value=NS(role="assistant", completion_text="还在装依赖，快好了"))
        patches = [
            patch.multiple(runtime, create=True, cfg=self.config, data_dir=Path(temp.name), wake=Mock(), send=AsyncMock(), log_shadow=Mock(),
                           context=NS(llm_generate=self.llm), transcript=NS(find=lambda chat, mid: self.message if mid == "req" else None),
                           request_messages=ContextVar("job_current", default=frozenset({"req"}))),
            patch.object(job, "execute", self.fake),
            patch.object(sandbox_io, "inputs", AsyncMock(return_value={})),
            patch.object(job.Comp, "Plain", create=True, new=lambda text: text)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: [c.close() for c in job._dbs.values()] and job._dbs.clear())
        self.tool = job.JobTool()

    async def start(self, chat=A, **kw):
        return json.loads(await self.tool.call(chat, "start", request_msg_id="req", plan="我去弄，大概要十分钟", label="测", code="print(1)", **kw))

    def private(self, result):
        return result["只给你看"]

    async def run_to(self, job_id, **state):
        """让替身里的任务变成指定状态，跑一轮后台检查。"""
        self.fake.jobs[job_id].update(state)
        await job.tick()

    async def started(self, chat=A):
        return self.private(await self.start(chat))["编号"]

    async def test_disabled_does_nothing(self):
        self.config["sandbox"]["job_enabled"] = False
        self.assertIn("没开", await self.tool.call(A, "start", request_msg_id="req", plan="x", code="print(1)"))
        self.assertEqual(self.fake.calls, [])

    async def test_queue_position_and_chat_and_total_limits(self):
        first, second, third = [await self.start(A) for _ in range(3)]
        self.assertEqual([self.private(r)["状态"] for r in (first, second, third)], ["运行中", "运行中", "排队"])
        self.assertEqual(self.private(third)["排位"], 1)       # 这个聊天已有 2 个在跑，第 3 个排队
        self.assertIn("前面还有0个", third["能对外说"])
        for chat in (B, B, C):
            await self.start(chat)
        self.assertEqual(len(self.fake.actions("start")), 5)    # 总共 5 个
        sixth = await self.start(D)
        self.assertEqual(self.private(sixth)["排位"], 2)       # 排在 A 的第 3 个后面
        self.assertEqual(len(self.fake.actions("start")), 5)

    async def test_queued_job_starts_when_slot_frees(self):
        ids = [await self.started(A) for _ in range(3)]
        await self.run_to(ids[0], state="finished", exit_code=0)
        self.assertEqual(len(self.fake.actions("start")), 3)
        self.assertEqual(self.fake.actions("start")[2]["id"], ids[2])

    async def test_twelve_per_chat_per_hour(self):
        for _ in range(12):
            await self.start(A)
        refused = await self.start(A)
        self.assertIn("12个", refused["能对外说"])
        self.assertIn("不会叫醒", self.private(refused)["提示"])
        self.assertEqual(len(self.fake.actions("start")), 2)
        self.assertEqual(len(job.rows("chat=?", A)), 12)
        self.assertEqual(self.private(await self.start(B))["状态"], "运行中")   # 按聊天算，别的聊天不受影响

    async def test_next_job_starts_before_she_is_woken(self):
        ids = [await self.started(A) for _ in range(3)]
        seen = []
        runtime.wake.side_effect = lambda *args: seen.extend(c["action"] for c in self.fake.calls)
        await self.run_to(ids[0], state="finished", exit_code=0)
        self.assertEqual(seen[-2:], ["remove", "start"])
        self.assertEqual(self.fake.actions("start")[-1]["id"], ids[2])
        runtime.wake.assert_called_once()
        self.assertEqual(job.rows("id=?", ids[0])[0]["state"], "done")

    async def test_status_tells_her_what_the_other_jobs_are_doing_now(self):
        ids = [await self.started(A) for _ in range(3)]
        await self.started(B)
        before = self.private(json.loads(await self.tool.call(A, "status", id=ids[1])))["这个聊天其他任务"]
        self.assertEqual(sorted(x["状态"] for x in before), ["在跑", "排队"])
        await self.run_to(ids[0], state="finished", exit_code=0)
        after = self.private(json.loads(await self.tool.call(A, "status", id=ids[0])))["这个聊天其他任务"]
        self.assertEqual([x["状态"] for x in after], ["在跑", "在跑"])

    async def test_job_that_just_left_the_queue_is_called_out(self):
        ids = [await self.started(A) for _ in range(3)]
        job.put(ids[2], created=time.time() - 30)
        await self.run_to(ids[0], state="finished", exit_code=0)
        self.assertNotIn("[不说]", runtime.wake.call_args.args[1])
        others = self.private(json.loads(await self.tool.call(A, "status", id=ids[0])))["这个聊天其他任务"]
        self.assertEqual(sorted(x["状态"] for x in others), sorted(["在跑", "刚从排队轮到，已经在跑"]))

    async def test_status_says_when_nothing_else_is_going_on(self):
        job_id = await self.started(C)
        self.assertEqual(self.private(json.loads(await self.tool.call(C, "status", id=job_id)))["这个聊天其他任务"], "没有")

    async def test_restart_while_closing_still_wakes_her_once(self):
        job_id = await self.started()
        job.put(job_id, state="closing", report=json.dumps({"结束原因": "完成了"}))
        await job.tick()
        runtime.wake.assert_called_once()
        self.assertIn("完成了", runtime.wake.call_args.args[1])
        self.assertEqual(job.rows("id=?", job_id)[0]["state"], "done")
        await job.tick()
        runtime.wake.assert_called_once()

    async def test_job_being_waited_on_is_not_closed_twice(self):
        job_id = await self.started()
        job.put(job_id, state="closing", report=json.dumps({"结束原因": "完成了"}))
        job._waited.add(job_id)
        self.addCleanup(job._waited.clear)
        await job.tick()
        runtime.wake.assert_not_called()

    async def test_failed_removal_still_wakes_her(self):
        job_id = await self.started()
        self.fake.jobs[job_id].update(state="finished", exit_code=0)
        real = self.fake.__call__
        async def broken(req):
            if req["action"] == "remove":
                raise RuntimeError("docker busy")
            return await real(req)
        with patch.object(job, "execute", broken):
            await job.tick()
        self.assertIn("完成", runtime.wake.call_args.args[1])
        self.assertEqual(job.rows("id=?", job_id)[0]["state"], "done")

    async def test_closing_job_counts_as_ended(self):
        job_id = await self.started()
        job.put(job_id, state="closing", report=json.dumps({"结束原因": "完成了"}))
        calls = len(self.fake.calls)
        self.assertIn("结束", json.loads(await self.tool.call(A, "status", id=job_id))["能对外说"])
        self.assertIn("结束", json.loads(await self.tool.call(A, "cancel", id=job_id))["能对外说"])
        self.assertEqual(len(self.fake.calls), calls)

    async def test_queued_job_cancelled_after_30_minutes_and_woken(self):
        ids = [await self.started(A) for _ in range(3)]
        job.put(ids[2], created=time.time() - 1801)
        await job.tick()
        self.assertEqual(job.rows("id=?", ids[2])[0]["state"], "done")
        reason = runtime.wake.call_args.args[1]
        self.assertEqual(runtime.wake.call_args.args[0], A)
        self.assertIn("30分钟", reason)

    async def test_cancel_queued_job_never_reaches_executor(self):
        ids = [await self.started(A) for _ in range(3)]
        result = json.loads(await self.tool.call(A, "cancel", id=ids[2]))
        self.assertIn("取消", result["能对外说"])
        self.assertEqual(self.fake.actions("stop"), [])
        runtime.wake.assert_not_called()

    async def test_shadow_chat_only_records(self):
        from ling_core import platform
        platform._groups["1"] = "G1"
        self.addCleanup(platform._groups.pop, "1", None)
        self.config["shadow_groups"] = ["1"]
        self.config["official"] = {"platform_id": "qqbot"}
        chat = "qqbot:GroupMessage:G1"
        self.assertIn("影子", await self.tool.call(chat, "start", request_msg_id="req", plan="x", code="print(1)"))
        self.assertEqual(self.fake.calls, [])
        runtime.log_shadow.assert_called_once()
        self.assertEqual(job.rows("1=1"), [])

    async def test_progress_every_300_seconds_at_most_4(self):
        job_id = await self.started()
        for elapsed in (299, 300, 610, 905, 1210, 1400):
            await self.run_to(job_id, elapsed=elapsed, tail="装包中")
        self.assertEqual(runtime.send.await_count, 4)
        sent = runtime.send.await_args_list[0]
        self.assertEqual(sent.args[0], A)
        self.assertEqual(sent.kwargs["reply_to"], "req")
        self.assertEqual(self.llm.await_args.kwargs["chat_provider_id"], "main")
        self.assertIn("装包中", self.llm.await_args.kwargs["prompt"])

    async def test_progress_skipped_when_model_fails(self):
        job_id = await self.started()
        self.llm.side_effect = RuntimeError("没回")
        await self.run_to(job_id, elapsed=300)
        await self.run_to(job_id, elapsed=320)
        self.llm.side_effect = None
        self.llm.return_value = NS(role="err", completion_text="")
        await self.run_to(job_id, elapsed=610)
        runtime.send.assert_not_awaited()
        self.assertEqual(job.rows("id=?", job_id)[0]["ticks"], 2)   # 这两次算过了，不会每 20 秒重写

    async def test_progress_skipped_when_send_fails(self):
        job_id = await self.started()
        runtime.send.side_effect = RuntimeError("发不出去")
        await self.run_to(job_id, elapsed=300)
        runtime.send.side_effect = None
        await self.run_to(job_id, elapsed=320)
        self.assertEqual(runtime.send.await_count, 1)

    async def test_every_ending_collects_and_wakes(self):
        picture = {"name": "a.png", "data": base64.b64encode(png()).decode()}
        cases = {"完成": dict(state="finished", exit_code=0),
                 "代码出错": dict(state="finished", exit_code=3),
                 "内存不够": dict(state="stopped", exit_code=137, oom=True),
                 "满25分钟": dict(state="running", elapsed=1500)}
        for word, state in cases.items():
            with self.subTest(word):
                runtime.wake.reset_mock()
                job_id = await self.started(B)
                self.fake.jobs[job_id].update(tail="一\n二\n最后一行", artifacts=[picture], installed={"pip": ["rich"], "apt": [], "npm": []},
                                              net={"requests": 7}, **state)
                await job.tick()
                if word == "满25分钟":
                    self.assertEqual(self.fake.actions("stop")[-1]["why"], "timeout")
                    runtime.wake.assert_not_called()
                    await job.tick()
                reason = runtime.wake.call_args.args[1]
                self.assertEqual(runtime.wake.call_args.args[0], B)
                for fact in (word, "测", "我去弄，大概要十分钟", job_id):
                    self.assertIn(fact, reason)
                self.assertNotIn("最后一行", reason)                # 输出是不可信内容，不进系统提示
                report = await self.tool.call(B, "status", id=job_id)
                for fact in (word, "最后一行", f"[图 sandbox:{job_id}_0]", "rich", "requests"):
                    self.assertIn(fact, report)
                self.assertEqual(self.fake.actions("collect")[-1]["id"], job_id)
                self.assertEqual(self.fake.actions("remove")[-1]["id"], job_id)
                self.assertEqual(job.rows("id=?", job_id)[0]["state"], "done")
                self.assertTrue((runtime.data_dir / "sandbox_results" / job_id / "result.json").exists())

    async def test_cancel_running_stops_collects_and_wakes(self):
        job_id = await self.started()
        result = json.loads(await self.tool.call(A, "cancel", id=job_id))
        self.assertEqual(self.fake.actions("stop")[0]["why"], "cancel")
        self.assertIn("叫停", result["能对外说"])
        await job.tick()
        self.assertIn("被取消", runtime.wake.call_args.args[1])
        self.assertIn("[不说]", runtime.wake.call_args.args[1])         # 叫停时已经说过了，别再报一遍
        self.assertEqual(len(self.fake.actions("collect")), 1)

    async def test_other_chat_cannot_cancel_or_see_job(self):
        job_id = await self.started(A)
        self.assertIn("没找到", json.loads(await self.tool.call(B, "cancel", id=job_id))["能对外说"])
        self.assertEqual(self.fake.actions("stop"), [])
        self.assertIn("没有长任务", json.loads(await self.tool.call(B, "list"))["能对外说"])

    async def test_restart_keeps_managing_running_jobs(self):
        job_id = await self.started()
        for conn in job._dbs.values():                     # 插件重启：内存全丢，只剩 jobs.sqlite3
            conn.close()
        job._dbs.clear()
        await self.run_to(job_id, state="finished", exit_code=0)
        self.assertIn("完成", runtime.wake.call_args.args[1])

    async def test_restart_treats_half_started_job_as_running(self):
        job_id = await self.started()
        job.put(job_id, state="starting", started=0)
        with patch.object(job, "tick", AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await job.loop()
        row = job.rows("id=?", job_id)[0]
        self.assertEqual(row["state"], "running")
        self.assertGreater(row["started"], 0)

    async def test_lost_container_is_marked_and_woken(self):
        job_id = await self.started()
        del self.fake.jobs[job_id]
        await job.tick()
        self.assertIn("没有了", runtime.wake.call_args.args[1])
        self.assertEqual(self.fake.actions("collect"), [])
        self.assertEqual(job.rows("id=?", job_id)[0]["state"], "done")

    async def test_supervisor_kill_at_limit_is_not_called_a_code_error(self):
        job_id = await self.started()
        await self.run_to(job_id, state="finished", exit_code=-9, elapsed=1500)
        self.assertIn("满25分钟", runtime.wake.call_args.args[1])
        self.assertNotIn("代码出错", runtime.wake.call_args.args[1])

    async def test_disk_already_gone_ends_and_wakes(self):
        job_id = await self.started()
        self.fake.jobs[job_id]["state"] = "finished"
        real = self.fake.__call__
        async def broken(req):
            return {"error": "gone"} if req["action"] == "collect" else await real(req)
        with patch.object(job, "execute", broken):
            await job.tick()
        self.assertIn("收不回来", runtime.wake.call_args.args[1])
        self.assertEqual(job.rows("id=?", job_id)[0]["state"], "done")
        self.assertIn("没拿到", await self.tool.call(A, "status", id=job_id))

    async def test_failed_collect_is_tried_again_next_round(self):
        job_id = await self.started()
        self.fake.jobs[job_id].update(state="finished", exit_code=0)
        real = self.fake.__call__
        async def broken(req):
            return {"error": "RuntimeError", "detail": "docker busy"} if req["action"] == "collect" else await real(req)
        with patch.object(job, "execute", broken):
            await job.tick()
        runtime.wake.assert_not_called()
        self.assertEqual(job.rows("id=?", job_id)[0]["state"], "running")
        await job.tick()
        self.assertIn("完成", runtime.wake.call_args.args[1])
        self.assertEqual(job.rows("id=?", job_id)[0]["state"], "done")

    async def test_input_files_are_dropped_from_cancelled_records(self):
        ids = [await self.started(A) for _ in range(3)]
        job.put(ids[2], files='{"a": "QQ=="}')
        await self.tool.call(A, "cancel", id=ids[2])
        await job.tick()
        self.assertEqual(job.rows("id=?", ids[2])[0]["files"], "{}")

    async def test_every_start_tells_the_requester(self):
        with patch.object(job, "before_lookup", AsyncMock(return_value="")) as notice:
            await self.start()
        self.assertEqual(notice.await_args.args[3], [60, job.RUN_LIMIT])

    async def test_waited_job_returns_result_in_the_same_call(self):
        async def done(_):
            for task in self.fake.jobs.values():
                task.update(state="finished", exit_code=0, tail="答案是42")
        turn = NS(background=False)
        token = job.progress_turn.set(turn)
        self.addCleanup(job.progress_turn.reset, token)
        with patch.object(job.asyncio, "sleep", done), patch.object(job, "before_lookup", AsyncMock(return_value="")) as notice:
            result = await self.tool.call(A, "start", request_msg_id="req", plan="我看看", code="print(1)", wait_seconds=30)
        self.assertIn("答案是42", result)
        self.assertEqual(notice.await_args.args[3], [15, 30])
        runtime.wake.assert_not_called()
        self.assertFalse(turn.background)                           # 结果就在这一轮，说完“开始了”不回话才算欠着
        self.assertEqual(len(self.fake.actions("remove")), 1)
        self.assertEqual(job._waited, set())

    async def test_waited_job_that_runs_long_goes_to_background(self):
        with patch.object(job.asyncio, "sleep", AsyncMock()):
            result = json.loads(await self.tool.call(A, "start", request_msg_id="req", plan="我看看", code="print(1)", wait_seconds=9))
        job_id = self.private(result)["编号"]
        self.assertEqual(self.private(result)["状态"], "运行中")
        self.assertEqual(len(self.fake.actions("status")), 3)
        await self.run_to(job_id, state="finished", exit_code=0)
        self.assertIn("完成", runtime.wake.call_args.args[1])

    async def test_loop_leaves_a_job_being_waited_on_alone(self):
        job_id = await self.started()
        self.fake.jobs[job_id]["state"] = "finished"
        job._waited.add(job_id)
        self.addCleanup(job._waited.clear)
        await job.tick()
        self.assertEqual(self.fake.actions("collect"), [])

    async def test_start_failure_is_not_reported_as_started(self):
        real = self.fake.__call__
        async def refused(req):
            return {"error": "bad_request", "detail": "x"} if req["action"] == "start" else await real(req)
        with patch.object(job, "execute", refused):
            result = json.loads(await self.tool.call(A, "start", request_msg_id="req", plan="我看看", code="print(1)"))
        self.assertIn("没能开始", result["能对外说"])
        self.assertIn("没能开始", runtime.wake.call_args.args[1])

    async def test_started_job_owes_no_reply_this_turn(self):
        turn = NS(background=False)
        token = job.progress_turn.set(turn)
        self.addCleanup(job.progress_turn.reset, token)
        with patch.object(job, "before_lookup", AsyncMock(return_value="")):
            await self.start()
        self.assertTrue(turn.background)

    async def test_retry_from_wake_turn_only_for_a_job_request(self):
        token = runtime.request_messages.set(frozenset())
        self.addCleanup(runtime.request_messages.reset, token)
        self.assertIn("未开始", await self.tool.call(A, "start", request_msg_id="req", plan="再来一次", code="print(1)"))
        with job.db() as conn:
            conn.execute("INSERT INTO jobs (id, chat, token, label, plan, code, files, request, created, state) "
                         "VALUES ('old','" + A + "','t','测','p','c','{}','req',0,'done')")
        with patch.object(job, "before_lookup", AsyncMock(return_value="")) as notice:
            result = json.loads(await self.tool.call(A, "start", request_msg_id="req", plan="再来一次", code="print(1)"))
        self.assertEqual(self.private(result)["状态"], "运行中")
        notice.assert_not_awaited()                                 # 上次已经说过，这句由她这一轮自己说

    async def test_progress_line_with_banned_wording_is_not_sent(self):
        job_id = await self.started()
        self.llm.return_value = NS(role="assistant", completion_text="这个数据我接住了，还在跑")
        await self.run_to(job_id, elapsed=300)
        runtime.send.assert_not_awaited()

    async def test_old_records_are_dropped(self):
        job_id = await self.started()
        job.put(job_id, state="done", created=time.time() - job.KEEP_RECORDS - 1)
        await job.tick()
        self.assertEqual(job.rows("id=?", job_id), [])

    async def test_loop_survives_a_failed_tick(self):
        with patch.object(job, "tick", AsyncMock(side_effect=[sqlite3.Error("锁住了"), None])) as tick, \
             patch.object(job.asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError])):
            with self.assertRaises(asyncio.CancelledError):
                await job.loop()
        self.assertEqual(tick.await_count, 2)

    async def test_failed_input_downloads_start_nothing(self):
        with patch.object(sandbox_io, "inputs", AsyncMock(side_effect=ValueError("公网地址被拒绝"))):
            result = await self.start(files=[{"name": "a", "url": "http://x"}])
        self.assertIn("没有开始", result["能对外说"])
        self.assertEqual(self.fake.calls, [])


if __name__ == "__main__":
    unittest.main()
