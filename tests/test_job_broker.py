"""任务沙箱执行器的纯逻辑测试。docker 和 mount 都是替身，真容器的隔离在服务器上另测。"""
import base64
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

SANDBOX = Path(__file__).resolve().parents[1] / "ops/sandbox"
A, B, C = "a" * 32, "b" * 32, "c" * 32
CHAT, OTHER = "0123456789abcdef", "fedcba9876543210"
TOKEN = "d" * 32
NOW = 2_000_000_000
CONFIG = {"job_image": "sha256:" + "e" * 64, "job_runtime": "ling-runsc-job", "job_network": "ling-jobs",
          "job_proxy": "http://172.30.0.1:3128"}


def load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", SANDBOX / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"fcntl": Mock(), "resource": Mock(), "grp": Mock()}):
        spec.loader.exec_module(module)
    return module


def start_request(job_id=A, chat=CHAT, **extra):
    return {"action": "start", "id": job_id, "chat": chat, "code": "print(1)", "files": {}, "token": TOKEN, **extra}


def b64(data):
    return base64.b64encode(data).decode()


class FakeDocker:
    """够执行器用的 docker：一张容器表，加上每次调用的记录。"""

    def __init__(self):
        self.boxes = {}
        self.calls = []
        self.left = {}     # 每个任务里 job_collect.py 会打印的内容
        self.fail = set()  # 这些子命令假装失败

    def add(self, job_id, chat=CHAT, age=0, running=True, oom=False, code=0):
        self.boxes[job_id] = NS(chat=chat, started=NOW - age, running=running, oom=oom, code=code, networks={"ling-jobs": {}})

    def find(self, verb):
        return [args for args in self.calls if args[0] == verb]

    def __call__(self, args, *, data=None, timeout=15):
        self.calls.append(args)
        if args[0] in self.fail:
            raise RuntimeError("container command failed: boom")
        return getattr(self, args[0])(args)

    def ps(self, args):
        return "".join(f"ling-job-{job_id} {box.chat} {box.started} {'running' if box.running else 'exited'}\n"
                       for job_id, box in self.boxes.items()).encode()

    def container(self, args):
        box = self.boxes.get(args[2].removeprefix("ling-job-"))
        if box is None:
            raise RuntimeError("container command failed: Error response from daemon: No such container: " + args[2])
        return json.dumps([{"State": {"Running": box.running, "OOMKilled": box.oom, "ExitCode": box.code},
                            "Config": {"Labels": {"ling.job.started": str(box.started)}},
                            "NetworkSettings": {"Networks": box.networks}}]).encode()

    def run(self, args):
        if "--detach" in args:
            labels = dict(args[i + 1].split("=", 1) for i, arg in enumerate(args) if arg == "--label")
            self.add(args[args.index("--name") + 1].removeprefix("ling-job-"), labels["ling.job.chat"], NOW - int(labels["ling.job.started"]))
            return b"container id\n"
        source = args[args.index("--mount") + 1].split(",")[1].removeprefix("source=")
        return b"WARNING: swap limit\n" + json.dumps(self.left.get(Path(source).parent.name, {})).encode() + b"\n"

    def exec(self, args):
        return json.dumps(self.left.get(args[1].removeprefix("ling-job-"), {})).encode() + b"\n"

    def network(self, args):
        del self.boxes[args[4].removeprefix("ling-job-")].networks[args[3]]
        return b""

    def kill(self, args):
        return b""

    def rm(self, args):
        del self.boxes[args[2].removeprefix("ling-job-")]
        return b""


class BrokerCase(unittest.TestCase):
    def setUp(self):
        self.mod = load("job")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.jobs = self.root / "jobs"
        self.jobs.mkdir()
        config = self.root / "config.json"
        config.write_text(json.dumps(CONFIG))
        self.docker = FakeDocker()
        self.mounted, self.commands, self.held, self.stuck = set(), [], False, set()
        self.free = 20 * 1024 ** 3
        self.tokens, self.net = self.root / "tokens", self.root / "net"
        self.tokens.mkdir()
        self.net.mkdir()
        for target, name, value in ((self.mod, "JOBS", str(self.jobs)), (self.mod, "ARCHIVE", str(self.root / "archive")),
                                    (self.mod, "TOKENS", str(self.tokens)), (self.mod, "NET", str(self.net)),
                                    (self.mod.os, "fchown", Mock()), (self.mod.os, "O_NOFOLLOW", 0), (self.mod.os, "O_NONBLOCK", 0),
                                    (self.mod, "CONFIG", str(config)), (self.mod, "invoke", self.docker), (self.mod, "host", self.host),
                                    (self.mod, "locked", self.locked),
                                    (self.mod.shutil, "disk_usage", lambda path: NS(free=self.free)),
                                    (self.mod.subprocess, "run", Mock(return_value=NS(returncode=0))),
                                    (self.mod.os.path, "ismount", lambda path: path in self.mounted),
                                    (self.mod.time, "time", lambda: NOW)):
            p = patch.object(target, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)

    def host(self, *args):
        self.commands.append(args)
        if args[0] == self.mod.FALLOCATE:
            Path(args[-1]).write_bytes(b"")
        if args[0] == self.mod.MOUNT:
            self.mounted.add(args[-1])
        if args[0] == self.mod.UMOUNT:
            if args[-1] in self.stuck:
                raise subprocess.CalledProcessError(32, args)
            self.assertTrue(Path(args[-1]).parent.joinpath("disk.img").exists())  # 卸载时盘文件一定还没删
            self.mounted.discard(args[-1])

    @contextlib.contextmanager
    def locked(self):
        self.held = True
        yield
        self.held = False

    def call(self, req):
        with patch.object(sys, "argv", ["job"]), patch.object(sys, "stdin", NS(buffer=io.BytesIO(json.dumps(req).encode()))):
            return self.mod.respond()

    def reap(self):
        with patch.object(sys, "argv", ["job", "reap"]):
            return self.mod.respond()

    def disk(self, job_id, mounted=True):
        """一块已经建好的临时盘。"""
        work = self.jobs / job_id / "work"
        work.mkdir(parents=True)
        (self.jobs / job_id / "disk.img").write_bytes(b"")
        if mounted:
            self.mounted.add(str(work))
        return work


class RequestTests(BrokerCase):
    def test_each_action_takes_exactly_its_own_fields(self):
        for good in (start_request(files={"a.txt": b64(b"x")}), {"action": "status", "id": A}, {"action": "stop", "id": A, "why": "cancel"},
                     {"action": "stop", "id": A, "why": "timeout"}, {"action": "collect", "id": A}, {"action": "remove", "id": A}, {"action": "list"}):
            self.mod.validate(good)

    def test_size_limits_are_inclusive(self):
        self.mod.validate(start_request(code="a" * 65536))
        self.mod.validate(start_request(files={f"f{i}": "" for i in range(6)}))
        self.mod.validate(start_request(files={"big": b64(bytes(32 * 1024 * 1024))}))

    def test_malformed_requests_are_refused(self):
        good = start_request()
        for bad in ([], "x", {}, {"action": "nope"}, {"action": ["start"]}, {**good, "image": "x"}, {**good, "mount": "/"},
                    {k: v for k, v in good.items() if k != "token"}, {"action": "list", "id": A}, {"action": "status", "id": A, "path": "/"},
                    {**good, "chat": "../../etc/passw"}, {**good, "chat": "0123456789ABCDEF"}, {**good, "chat": 7},
                    {**good, "token": "z" * 32}, {**good, "token": TOKEN + "\n"}, {**good, "token": None},
                    {**good, "code": 1}, {**good, "code": "a" * 65537}, {**good, "code": "\ud800"},
                    {**good, "files": []}, {**good, "files": {f"f{i}": "" for i in range(7)}},
                    {**good, "files": {"../x": ""}}, {**good, "files": {".hidden": ""}}, {**good, "files": {"a/b": ""}},
                    {**good, "files": {"a" * 81: ""}}, {**good, "files": {"a": 1}}, {**good, "files": {"a": "not base64!"}},
                    {**good, "files": {"big": b64(bytes(32 * 1024 * 1024 + 1))}},
                    {"action": "stop", "id": A, "why": "later"}, {"action": "stop", "id": A, "why": ["cancel"]}):
            with self.subTest(bad=repr(bad)[:60]), self.assertRaises(ValueError):
                self.mod.validate(bad)

    def test_job_id_must_be_32_lowercase_hex_for_every_action(self):
        for bad in ("../../etc/passwd", "../" + "a" * 29, "a" * 31, "a" * 33, "A" * 32, A + "\n", "a" * 31 + "/", "", 7, None, [A]):
            for req in (start_request(job_id=bad), {"action": "status", "id": bad}, {"action": "collect", "id": bad},
                        {"action": "remove", "id": bad}, {"action": "stop", "id": bad, "why": "cancel"}):
                with self.subTest(id=bad, action=req["action"]):
                    self.assertIn("error", self.call(req))
        self.assertEqual(self.docker.calls, [])
        self.assertEqual(self.commands, [])

    def test_drop_disk_checks_the_id_before_touching_anything(self):
        outside = self.root / "precious"
        outside.mkdir()
        (outside / "keep.txt").write_text("x")
        for bad in ("../precious", "..", "", "a" * 31 + "/", None):
            with self.subTest(id=bad), self.assertRaises(ValueError):
                self.mod.drop_disk(bad)
        self.assertTrue((outside / "keep.txt").exists())
        self.assertEqual(self.commands, [])

    def test_only_the_reap_argument_exists(self):
        with patch.object(sys, "argv", ["job", "status"]):
            self.assertEqual(self.mod.respond()["error"], "ValueError")
        self.assertEqual(self.docker.calls, [])

    def test_bad_input_comes_back_as_an_error_reply(self):
        for raw in (b"not json", b"", json.dumps(start_request(chat="x")).encode()):
            with patch.object(sys, "argv", ["job"]), patch.object(sys, "stdin", NS(buffer=io.BytesIO(raw))):
                self.assertEqual(set(self.mod.respond()), {"error", "detail"})
        with patch.object(sys, "argv", ["job"]), patch.object(self.mod, "MAX_REQUEST", 3), \
             patch.object(sys, "stdin", NS(buffer=io.BytesIO(b"{}   "))):
            self.assertIn("too large", self.mod.respond()["detail"])


class StartTests(BrokerCase):
    def fill(self, count, chat=None, running=True):
        for index in range(count):
            self.docker.add(f"{index:032x}", chat=chat or f"{index:016x}", running=running)

    def forget(self):
        self.docker.calls.clear()
        self.commands.clear()

    def assertRefused(self, code, req=None):
        reply = self.call(req or start_request())
        self.assertEqual(reply["error"], code)
        self.assertTrue(reply["detail"])
        self.assertEqual(self.docker.find("run"), [])
        self.assertEqual(self.commands, [])

    def test_fifth_job_starts_and_sixth_is_busy(self):
        self.fill(4)
        self.assertEqual(self.call(start_request()), {"ok": True, "started": NOW})
        self.forget()
        self.assertRefused("busy", start_request(B))

    def test_jobs_waiting_for_collection_still_hold_their_slot(self):
        self.fill(5, running=False)
        self.assertRefused("busy")

    def test_third_job_in_one_chat_is_refused_but_other_chats_go_on(self):
        self.docker.add(B, chat=CHAT)
        self.assertEqual(self.call(start_request())["ok"], True)
        self.forget()
        self.assertRefused("chat_busy", start_request(C))
        self.assertEqual(self.call(start_request(C, chat=OTHER))["ok"], True)

    def test_low_disk_threshold_is_8_gib(self):
        self.free = 8 * 1024 ** 3 - 1
        self.assertRefused("low_disk")
        self.free = 8 * 1024 ** 3
        self.assertEqual(self.call(start_request())["ok"], True)

    def test_same_id_is_refused_while_its_container_or_disk_exists(self):
        self.docker.add(A, chat=OTHER)
        self.assertRefused("exists")
        del self.docker.boxes[A]
        self.docker.calls.clear()
        self.disk(A)
        self.assertRefused("exists")

    def test_caps_and_creation_all_run_under_the_lock(self):
        seen = []
        real = self.mod.invoke
        with patch.object(self.mod, "invoke", lambda args, **kw: seen.append((args[0], self.held)) or real(args, **kw)):
            self.assertEqual(self.call(start_request())["ok"], True)
        self.assertEqual({verb for verb, _ in seen}, {"ps", "run"})
        self.assertTrue(all(held for _, held in seen))

    def test_disk_is_built_with_fixed_commands_then_filled(self):
        self.call(start_request(code="print('你好')", files={"a.txt": b64(b"data")}))
        work = str(self.jobs / A / "work")
        image = str(self.jobs / A / "disk.img")
        self.assertEqual(self.commands, [(self.mod.FALLOCATE, "--length", str(2 * 1024 ** 3), image), (self.mod.MKFS, "-q", "-F", "-m", "0", image),
                                         (self.mod.MOUNT, "-t", "ext4", "-o", "loop,nosuid,nodev", image, work)])
        self.assertTrue(all(args[0].startswith("/usr/") for args in self.commands))
        self.assertEqual(Path(work, "job.py").read_text(encoding="utf8"), "print('你好')")
        self.assertEqual(Path(work, "input/a.txt").read_bytes(), b"data")
        self.assertTrue(Path(work, "output").is_dir())

    def test_container_comes_only_from_fixed_settings(self):
        for sub in ("common", f"chats/{CHAT}", f"chats/{OTHER}"):
            (self.root / "archive" / sub).mkdir(parents=True)
        self.call(start_request())
        args = self.docker.find("run")[0]
        for flag in ("--cap-drop=ALL", "--security-opt=no-new-privileges:true", "--user=0:0", "--pids-limit=256", "--cpus=1", "--memory=1536m",
                     "--memory-swap=1536m", "--cgroup-parent=ling-jobs.slice", "--runtime=ling-runsc-job", "--network=ling-jobs", "--pull=never"):
            self.assertIn(flag, args)
        self.assertNotIn("--privileged", args)
        self.assertEqual({a.removeprefix("--cap-add=") for a in args if a.startswith("--cap-add")},
                         {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "KILL"})
        self.assertEqual(args[args.index("--name") + 1], "ling-job-" + A)
        self.assertEqual([args[i + 1] for i, a in enumerate(args) if a == "--label"],
                         ["ling.job=true", f"ling.job.chat={CHAT}", f"ling.job.started={NOW}"])
        self.assertEqual(args[-4:], [CONFIG["job_image"], "/usr/local/bin/python", "-I", "/opt/job_supervisor.py"])
        proxy = f"http://job:{TOKEN}@172.30.0.1:3128"
        self.assertEqual([args[i + 1] for i, a in enumerate(args) if a == "--env"],
                         [*(f"{name}={proxy}" for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")),
                          "NO_PROXY=localhost,127.0.0.1", "no_proxy=localhost,127.0.0.1"])
        archive = (self.root / "archive").resolve()
        self.assertEqual([args[i + 1] for i, a in enumerate(args) if a == "--mount"],
                         [f"type=bind,source={self.jobs / A / 'work'},target=/work",
                          f"type=bind,source={archive / 'common'},target=/work/keep/common,readonly",
                          f"type=bind,source={archive / 'chats' / CHAT},target=/work/keep/chat,readonly"])

    def test_unverified_image_starts_nothing(self):
        Path(self.mod.CONFIG).write_text(json.dumps({**CONFIG, "job_image": "ubuntu:latest"}))
        self.assertEqual(self.call(start_request())["error"], "ValueError")
        self.assertEqual(self.docker.find("run"), [])
        self.assertEqual(self.commands, [])

    def test_failed_run_leaves_no_disk_behind(self):
        self.docker.fail = {"run"}
        self.assertEqual(self.call(start_request())["error"], "RuntimeError")
        self.assertEqual(self.commands[-1][0], self.mod.UMOUNT)
        self.assertFalse((self.jobs / A).exists())
        self.assertEqual(self.mounted, set())


class StateTests(BrokerCase):
    def status(self, left=None, stopped=False, **box):
        self.docker.add(A, age=100, **box)
        self.docker.left[A] = {} if left is None else left
        self.disk(A)
        if stopped:
            (self.jobs / A / "stopped").write_text("cancel")
        return self.call({"action": "status", "id": A})

    def test_running_reports_progress_and_tail_from_inside_the_container(self):
        reply = self.status({"exit": {}, "progress": "第 3/20 张", "tail": "ok\n"})
        self.assertEqual(reply, {"state": "running", "exit_code": None, "oom": False, "elapsed": 100, "progress": "第 3/20 张", "tail": "ok\n"})
        self.assertEqual(len(self.docker.find("exec")), 1)
        self.assertEqual(self.docker.find("run"), [])

    def test_finished_uses_the_supervisor_record(self):
        reply = self.status({"exit": {"exit_code": 3, "killed": False, "seconds": 42}})
        self.assertEqual((reply["state"], reply["exit_code"], reply["elapsed"]), ("finished", 3, 42))

    def test_stop_after_the_code_ended_keeps_it_finished(self):
        reply = self.status({"exit": {"exit_code": 0, "killed": False, "seconds": 5}}, stopped=True)
        self.assertEqual((reply["state"], reply["exit_code"]), ("finished", 0))

    def test_killed_by_stop_or_deadline_is_stopped(self):
        reply = self.status({"exit": {"exit_code": -9, "killed": True, "seconds": 1500}})
        self.assertEqual((reply["state"], reply["exit_code"]), ("stopped", -9))

    def test_stop_marker_counts_before_the_supervisor_has_written(self):
        reply = self.status({}, stopped=True)
        self.assertEqual((reply["state"], reply["exit_code"]), ("stopped", None))

    def test_container_killed_for_memory_reports_finished_with_oom(self):
        reply = self.status({"progress": "写到一半", "tail": "last line"}, running=False, oom=True, code=137)
        self.assertEqual(reply, {"state": "finished", "exit_code": 137, "oom": True, "elapsed": 100, "progress": "写到一半", "tail": "last line"})
        self.assertEqual(self.docker.find("exec"), [])       # 容器死了，只能走一次性容器
        self.assertEqual(len(self.docker.find("run")), 1)

    def test_memory_kill_counts_even_when_docker_misses_the_flag(self):
        self.assertTrue(self.status(running=False, oom=False, code=137)["oom"])

    def test_plain_failures_are_not_called_memory(self):
        self.assertFalse(self.status(running=False, oom=False, code=1)["oom"])

    def test_kill_recorded_by_the_supervisor_is_not_called_memory(self):
        self.assertFalse(self.status({"exit": {"exit_code": -9, "killed": True, "seconds": 5}}, running=False, oom=False, code=137)["oom"])

    def test_container_killed_for_memory_after_stop_reports_stopped_with_oom(self):
        reply = self.status({}, stopped=True, running=False, oom=True, code=137)
        self.assertEqual((reply["state"], reply["exit_code"], reply["oom"]), ("stopped", 137, True))

    def test_job_process_killed_for_memory_with_supervisor_alive(self):
        reply = self.status({"exit": {"exit_code": -9, "killed": False, "seconds": 9}}, oom=True)
        self.assertEqual((reply["state"], reply["exit_code"], reply["oom"]), ("finished", -9, True))

    def test_container_gone(self):
        self.assertEqual(self.call({"action": "status", "id": A}),
                         {"state": "gone", "exit_code": None, "oom": False, "elapsed": 0, "progress": "", "tail": ""})

    def test_broken_or_forged_readings_stay_inside_the_contract(self):
        for left in (["not", "a", "dict"], {"exit": {"exit_code": "0"}}, {"exit": {"exit_code": True}}, {"exit": 5}):
            with self.subTest(left=left):
                shutil.rmtree(self.jobs / A, ignore_errors=True)
                self.assertEqual(self.status(left)["state"], "running")

    def test_job_controlled_text_is_bounded_and_clean(self):
        reply = self.status({"progress": "p" * 1000, "tail": "t" * 90000 + "\ud800", "exit": {"exit_code": 0, "seconds": "soon"}})
        self.assertEqual(len(reply["progress"]), 300)
        self.assertEqual(len(reply["tail"]), 4096)
        reply["tail"].encode("utf8")
        self.assertEqual(reply["elapsed"], 100)

    def test_unreadable_container_still_answers(self):
        self.docker.fail = {"exec"}
        self.assertEqual(self.status({})["state"], "running")

    def test_list_reports_state_and_age(self):
        self.docker.add(A, age=10)
        self.docker.add(B, chat=OTHER, age=20)
        self.docker.left[B] = {"exit": {"exit_code": 0, "killed": False}}
        self.docker.add("not-a-job", age=5)
        self.assertEqual(self.call({"action": "list"}),
                         {"jobs": [{"id": A, "chat": CHAT, "age": 10, "state": "running"}, {"id": B, "chat": OTHER, "age": 20, "state": "finished"}]})


class NetworkPassTests(BrokerCase):
    def pass_of(self, job_id):
        return self.tokens / f"{job_id}.json"

    def give_pass(self, job_id):
        self.pass_of(job_id).write_text("{}")

    def test_start_gives_the_proxy_a_pass_before_the_container_runs(self):
        seen = {}
        real = self.docker.run
        def run(args):
            seen.update(json.loads(self.pass_of(A).read_text()))
            return real(args)
        with patch.object(self.docker, "run", run):
            self.call(start_request())
        self.assertEqual(seen, {"token": TOKEN, "started": NOW})
        self.assertEqual([p.name for p in self.tokens.iterdir()], [f"{A}.json"])   # 临时名不留下，代理只认 .json
        self.mod.os.fchown.assert_called_once()

    def test_failed_start_leaves_no_pass(self):
        self.docker.fail.add("run")
        self.call(start_request())
        self.assertFalse(self.pass_of(A).exists())

    def test_stop_takes_the_pass_back_first_even_for_a_dead_container(self):
        for box in ({"running": True}, {"running": False}):
            with self.subTest(box):
                self.docker.boxes.clear()
                self.docker.add(A, **box)
                self.give_pass(A)
                self.docker.fail.add("kill")
                self.call({"action": "stop", "id": A, "why": "timeout"})
                self.docker.fail.discard("kill")
                self.assertFalse(self.pass_of(A).exists())

    def test_remove_and_reap_take_the_pass_back(self):
        self.docker.add(A)
        self.disk(A)
        self.give_pass(A)
        self.call({"action": "remove", "id": A})
        self.assertFalse(self.pass_of(A).exists())
        self.disk(B)
        self.give_pass(B)
        self.reap()
        self.assertFalse(self.pass_of(B).exists())

    def test_collect_reports_what_the_proxy_recorded(self):
        self.docker.add(A)
        self.disk(A)
        self.docker.left[A] = CollectTests.REPORT
        sites = {f"site{i}.example": i for i in range(30)}
        (self.net / f"{A}.json").write_text(json.dumps({"requests": 7, "down": 5 * 1024 * 1024, "up": 2048, "blocked": 1, "sites": sites}))
        net = self.call({"action": "collect", "id": A})["net"]
        self.assertEqual({k: net[k] for k in ("requests", "down_kb", "up_kb", "blocked")}, {"requests": 7, "down_kb": 5120, "up_kb": 2, "blocked": 1})
        self.assertEqual(len(net["sites"]), 20)
        self.assertEqual(net["sites"]["site29.example"], 29)
        self.assertNotIn("site0.example", net["sites"])

    def test_collect_survives_a_broken_or_missing_record(self):
        self.docker.add(A)
        self.disk(A)
        self.docker.left[A] = CollectTests.REPORT
        self.assertEqual(self.call({"action": "collect", "id": A})["net"], {})
        for broken in ("not json", "[]", '{"requests": 1}', '{"requests":1,"down":0,"up":0,"blocked":0,"sites":[]}'):
            (self.net / f"{A}.json").write_text(broken)
            self.assertEqual(self.call({"action": "collect", "id": A})["net"], {})


class StopRemoveTests(BrokerCase):
    def test_stop_cuts_network_signals_and_leaves_files(self):
        self.docker.add(A)
        work = self.disk(A)
        (work / "keep.txt").write_text("x")
        self.assertEqual(self.call({"action": "stop", "id": A, "why": "cancel"}), {"ok": True})
        self.assertEqual(self.docker.find("network"), [["network", "disconnect", "--force", "ling-jobs", "ling-job-" + A]])
        self.assertEqual(self.docker.find("kill"), [["kill", "--signal=SIGUSR1", "ling-job-" + A]])
        self.assertEqual((self.jobs / A / "stopped").read_text(), "cancel")
        self.assertTrue((work / "keep.txt").exists())

    def test_stop_can_be_repeated(self):
        self.docker.add(A)
        self.disk(A)
        for _ in range(2):
            self.assertEqual(self.call({"action": "stop", "id": A, "why": "timeout"}), {"ok": True})
        self.assertEqual(len(self.docker.find("network")), 1)

    def test_stop_on_dead_or_missing_container_is_a_quiet_success(self):
        self.docker.add(A, running=False, oom=True)
        self.disk(A)
        for job_id in (A, B):
            self.assertEqual(self.call({"action": "stop", "id": job_id, "why": "cancel"}), {"ok": True})
        self.assertEqual(self.docker.find("kill"), [])
        self.assertFalse((self.jobs / A / "stopped").exists())      # 自己死的，后面不能报成被停的

    def test_failed_disconnect_is_reported_and_leaves_stop_retryable(self):
        self.docker.add(A)
        self.disk(A)
        self.docker.fail = {"network"}
        self.assertEqual(self.call({"action": "stop", "id": A, "why": "timeout"})["error"], "RuntimeError")
        self.assertEqual(len(self.docker.find("kill")), 1)          # 断网失败也不耽误杀进程
        self.assertFalse((self.jobs / A / "stopped").exists())

    def test_remove_deletes_container_then_unmounts_then_deletes_and_can_repeat(self):
        self.docker.add(A)
        self.disk(A)
        for _ in range(2):
            self.assertEqual(self.call({"action": "remove", "id": A}), {"ok": True})
        self.assertEqual(self.docker.boxes, {})
        self.assertEqual(self.commands, [(self.mod.UMOUNT, str(self.jobs / A / "work"))])
        self.assertFalse((self.jobs / A).exists())

    def test_failed_umount_deletes_nothing(self):
        self.docker.add(A)
        work = self.disk(A)
        (work / "data").write_text("x")
        self.stuck.add(str(work))
        self.assertEqual(self.call({"action": "remove", "id": A})["error"], "CalledProcessError")
        self.assertTrue((work / "data").exists())

    def test_stop_and_remove_hold_the_lock(self):
        self.docker.add(A)
        self.disk(A)
        seen = []
        real = self.mod.invoke
        with patch.object(self.mod, "invoke", lambda args, **kw: seen.append(self.held) or real(args, **kw)):
            self.call({"action": "stop", "id": A, "why": "cancel"})
            self.call({"action": "remove", "id": A})
        self.assertTrue(all(seen))


class CollectTests(BrokerCase):
    REPORT = {"artifacts": [{"name": "a.png", "data": "QQ=="}], "tail": "bye", "exit": {"exit_code": 0, "killed": False}, "disk_mb": 12,
              "installed": {"pip": ["requests==2.32"], "apt": [], "npm": []}}

    def test_reply_shape_and_readonly_disposable_container(self):
        self.docker.add(A)
        self.disk(A)
        self.docker.left[A] = self.REPORT
        self.assertEqual(self.call({"action": "collect", "id": A}), {"tail": "bye", "exit_code": 0, "oom": False, "artifacts": self.REPORT["artifacts"],
                                                                     "installed": self.REPORT["installed"], "net": {}, "disk_mb": 12})
        self.assertEqual(self.docker.find("exec"), [])
        args = self.docker.find("run")[0]
        for flag in ("--rm", "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true", "--runtime=ling-runsc-job"):
            self.assertIn(flag, args)
        self.assertIn(f"type=bind,source={self.jobs / A / 'work'},target=/work,readonly", args)
        self.assertEqual(args[-4:], [CONFIG["job_image"], "/usr/local/bin/python", "-I", "/opt/job_collect.py"])
        self.assertEqual(self.mod.subprocess.run.call_args.args[0][1:3], ["rm", "-f"])

    def test_container_killed_for_memory_can_still_be_collected(self):
        self.docker.add(A, running=False, oom=True, code=137)
        self.disk(A)
        self.docker.left[A] = {**self.REPORT, "exit": {}}
        reply = self.call({"action": "collect", "id": A})
        self.assertEqual((reply["exit_code"], reply["oom"], reply["tail"]), (137, True, "bye"))

    def test_collect_without_a_mounted_disk_is_gone(self):
        self.assertEqual(self.call({"action": "collect", "id": A})["error"], "gone")
        self.assertEqual(self.docker.calls, [])


class ReapTests(BrokerCase):
    def test_stop_happens_at_1500_seconds_and_not_before(self):
        self.docker.add(A, age=1499)
        self.docker.add(B, age=1500)
        self.disk(A), self.disk(B)
        self.assertEqual(self.reap(), {"stopped": [B], "removed": [], "cleaned": [], "failed": []})
        self.assertEqual((self.jobs / B / "stopped").read_text(), "timeout")
        self.assertEqual([args[-1] for args in self.docker.find("kill")], ["ling-job-" + B])

    def test_remove_happens_at_1800_seconds_and_not_before(self):
        self.docker.add(A, age=1799)
        self.docker.add(B, age=1800)
        self.disk(A), self.disk(B)
        (self.jobs / A / "stopped").write_text("timeout")
        self.assertEqual(self.reap(), {"stopped": [], "removed": [B], "cleaned": [], "failed": []})
        self.assertIn(A, self.docker.boxes)
        self.assertNotIn(B, self.docker.boxes)
        self.assertFalse((self.jobs / B).exists())

    def test_finished_container_still_loses_its_network_at_the_deadline(self):
        self.docker.add(A, age=1500)
        self.disk(A)
        self.assertEqual(self.reap()["stopped"], [A])
        self.assertEqual(self.docker.boxes[A].networks, {})

    def test_stopped_and_dead_containers_are_left_until_removal(self):
        self.docker.add(A, age=1600)
        self.docker.add(B, age=1600, running=False)
        self.disk(A), self.disk(B)
        (self.jobs / A / "stopped").write_text("cancel")
        self.assertEqual(self.reap(), {"stopped": [], "removed": [], "cleaned": [], "failed": []})
        self.assertEqual(self.docker.find("kill"), [])

    def test_disks_without_a_container_are_cleaned_and_others_kept(self):
        self.docker.add(A, age=10)
        self.disk(A), self.disk(B)
        self.assertEqual(self.reap()["cleaned"], [B])
        self.assertTrue((self.jobs / A).exists())
        self.assertFalse((self.jobs / B).exists())

    def test_folders_that_are_not_job_ids_are_never_touched(self):
        for name in ("not-a-job", "A" * 32, "a" * 31):
            (self.jobs / name).mkdir()
        self.assertEqual(self.reap()["cleaned"], [])
        self.assertEqual(self.commands, [])
        self.assertEqual(len(list(self.jobs.iterdir())), 3)

    def test_one_failing_job_does_not_block_the_rest(self):
        self.docker.add(A, age=1800)
        self.docker.add(B, age=1800)
        self.stuck.add(str(self.disk(A)))
        self.disk(B), self.disk(C)
        report = self.reap()
        self.assertEqual((report["removed"], report["cleaned"]), ([B], [C]))
        self.assertEqual([entry["id"] for entry in report["failed"]], [A])
        self.assertTrue((self.jobs / A).exists())
        self.stuck.clear()
        self.assertEqual(self.reap()["cleaned"], [A])               # 下一轮定时器接着清
        self.assertEqual(list(self.jobs.iterdir()), [])

    def test_reap_with_docker_down_deletes_no_disks(self):
        self.disk(A)
        self.docker.fail = {"ps"}
        self.assertEqual(self.reap()["error"], "RuntimeError")
        self.assertTrue((self.jobs / A).exists())

    def test_reap_holds_the_lock(self):
        held = []
        real = self.mod.invoke
        with patch.object(self.mod, "invoke", lambda args, **kw: held.append(self.held) or real(args, **kw)):
            self.reap()
        self.assertEqual(held, [True])


class CollectorScriptTests(unittest.TestCase):
    def setUp(self):
        self.mod = load("job_collect")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / ".job"
        self.state.mkdir()
        self.output = self.root / "output"
        self.output.mkdir()
        for target, name, value in ((self.mod, "STATE", str(self.state)), (self.mod, "OUTPUT", self.output), (os, "O_NOFOLLOW", 0), (os, "O_NONBLOCK", 0)):
            p = patch.object(target, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)

    def test_artifacts_keep_the_exporter_structure_and_rules(self):
        (self.output / "plot.png").write_bytes(b"png")
        (self.output / "note.txt").write_text("hi")
        (self.output / "tool.exe").write_bytes(b"x")
        (self.output / "bad name.txt").write_text("x")
        (self.output / "folder.txt").mkdir()
        (self.output / "huge.txt").write_bytes(bytes(2 * 1024 * 1024 + 1))
        self.assertEqual(self.mod.artifacts(), [{"name": "note.txt", "data": b64(b"hi")}, {"name": "plot.png", "data": b64(b"png")}])

    def test_artifacts_stop_at_six_files(self):
        for index in range(8):
            (self.output / f"{index}.txt").write_text("x")
        self.assertEqual([item["name"] for item in self.mod.artifacts()], [f"{index}.txt" for index in range(6)])

    def test_output_tail_reads_only_the_end(self):
        (self.state / "output.log").write_bytes(b"a" * 9000 + b"end")
        self.assertEqual(self.mod.output_tail(8192), "a" * 8189 + "end")

    def test_packages_are_listed_per_manager(self):
        site_folder = self.root / "site"
        (site_folder / "numpy-2.1.0.dist-info").mkdir(parents=True)
        (site_folder / "numpy").mkdir()
        modules = self.root / "node"
        (modules / "left-pad").mkdir(parents=True)
        (modules / "left-pad/package.json").write_text('{"name": "left-pad", "version": "1.3.0"}')
        (modules / "@scope/tool").mkdir(parents=True)
        (modules / "@scope/tool/package.json").write_text('{"name": "@scope/tool", "version": "2.0.0"}')
        (modules / "broken").mkdir()
        (modules / "broken/package.json").write_text("{")
        status = ("Package: curl\nStatus: install ok installed\nPriority: optional\nVersion: 8.5\nDescription: x\n Package: fake\n\n"
                  "Package: gone\nStatus: deinstall ok config-files\nVersion: 1.0\n\n")
        real = self.mod.read_end
        with patch.object(self.mod.site, "getsitepackages", return_value=[str(site_folder)]), \
             patch.object(self.mod, "read_end", lambda path, limit: status.encode() if path == "/var/lib/dpkg/status" else real(path, limit)):
            found = self.mod.packages([str(modules)])
        self.assertEqual(found, {"pip": {"numpy==2.1.0"}, "apt": {"curl=8.5"}, "npm": {"left-pad@1.3.0", "@scope/tool@2.0.0"}})

    def test_installed_is_what_the_job_added_to_the_pristine_image(self):
        (self.state / "packages.json").write_text(json.dumps({"pip": ["numpy==2.1.0", "requests==2.32"], "apt": ["curl=8.5"], "npm": ["left-pad@1.3.0"]}))
        with patch.object(self.mod, "packages", return_value={"pip": {"numpy==2.1.0"}, "apt": {"curl=8.5"}, "npm": set()}):
            self.assertEqual(self.mod.installed(), {"pip": ["requests==2.32"], "apt": [], "npm": ["left-pad@1.3.0"]})

    def test_installed_survives_a_missing_or_forged_snapshot(self):
        base = {"pip": set(), "apt": set(), "npm": set()}
        empty = {"pip": [], "apt": [], "npm": []}
        with patch.object(self.mod, "packages", return_value=base):
            self.assertEqual(self.mod.installed(), empty)
            for forged in ('"text"', "[1]", '{"pip": 5, "apt": null, "npm": [1, {}]}', "[" * 100000):
                with self.subTest(forged=forged[:20]):
                    (self.state / "packages.json").write_text(forged)
                    self.assertEqual(self.mod.installed(), empty)

    def test_status_reads_progress_and_exit_record(self):
        (self.state / "exit.json").write_text('{"exit_code": 1, "killed": false}')
        with patch.object(self.mod, "read_end", wraps=self.mod.read_end) as reader:
            result = self.mod.status()
        self.assertEqual(result["exit"], {"exit_code": 1, "killed": False})
        self.assertIn(("/work/progress.txt", 1200), [call.args for call in reader.call_args_list])


class SupervisorScriptTests(unittest.TestCase):
    """用排好的时钟和事件驱动 PID 1 的主循环。"""

    class Idle(Exception):
        pass

    def setUp(self):
        self.mod = load("job_supervisor")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / ".job"
        self.clock = 0.0
        self.chunks = []
        self.exit_at = None       # 第几个循环主程序自己结束，None 表示不会自己结束
        self.status = 0
        self.ticks = 0
        self.dead = False
        self.killed = 0
        self.seen_exit = False
        self.on_tick = None
        self.events = []
        self.handlers = {}
        supervisor = self

        class Selector:
            def __init__(self):
                self.files = {}

            def register(self, fileobj, events):
                self.files[fileobj] = 7

            def unregister(self, fileobj):
                del self.files[fileobj]

            def get_map(self):
                return self.files

            def select(self, timeout):
                supervisor.ticks += 1
                supervisor.clock += 1
                if supervisor.on_tick:
                    supervisor.on_tick(supervisor.ticks)
                return [(NS(fd=7, fileobj=obj), 1) for obj in self.files]

        for target, name, value in ((self.mod, "STATE", self.state), (self.mod.selectors, "DefaultSelector", Selector),
                                    (self.mod.subprocess, "Popen", lambda *a, **k: NS(pid=100, stdout="pipe")),
                                    (self.mod.subprocess, "run", lambda args, **k: self.events.append("snapshot")),
                                    (self.mod.time, "monotonic", lambda: self.clock), (os, "getpid", lambda: 1), (os, "read", self.read),
                                    (os, "kill", self.kill), (os, "waitpid", self.waitpid), (os, "WNOHANG", 1),
                                    (os, "waitstatus_to_exitcode", lambda status: status),
                                    (self.mod.signal, "signal", lambda number, handler: self.handlers.__setitem__(number, handler)),
                                    (self.mod.signal, "pause", self.pause), (self.mod.signal, "SIGUSR1", 10), (self.mod.signal, "SIGKILL", 9)):
            p = patch.object(target, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)

    def read(self, fd, size):
        if self.chunks:
            return self.chunks.pop(0)
        return b"" if self.dead else b"."

    def kill(self, pid, signum):
        self.assertEqual((pid, signum), (-1, 9))
        self.killed += 1
        if not self.dead:
            self.dead, self.status = True, -9

    def waitpid(self, pid, flags):
        if self.exit_at is not None and self.ticks >= self.exit_at:
            self.dead = True
        if self.dead and not self.seen_exit:
            self.seen_exit = True
            return 100, self.status
        return 0, 0

    def pause(self):
        raise self.Idle

    def run_it(self):
        with self.assertRaises(self.Idle):
            self.mod.main()
        return json.loads((self.state / "exit.json").read_text())

    def test_code_that_exits_on_its_own(self):
        self.state.parent.mkdir(exist_ok=True)
        self.chunks = [b"hello\n"]
        self.exit_at, self.status = 2, 3
        record = self.run_it()
        self.assertEqual((record["exit_code"], record["killed"]), (3, False))
        self.assertTrue((self.state / "output.log").read_bytes().startswith(b"hello\n"))
        self.assertFalse((self.state / "reserve").exists())
        self.assertGreaterEqual(self.killed, 1)                      # 主程序结束后顺手清掉留下的后台进程

    def test_snapshot_is_taken_before_the_exit_record(self):
        self.exit_at = 1
        real = os.replace
        order = self.events

        def spy(source, target):
            order.append(Path(target).name)
            real(source, target)

        with patch.object(self.mod.os, "replace", spy):
            self.run_it()
        self.assertEqual(order[-2:], ["snapshot", "exit.json"])

    def test_sigusr1_kills_the_job_and_marks_it(self):
        self.on_tick = lambda tick: tick == 3 and self.handlers[10](10, None)
        record = self.run_it()
        self.assertEqual((record["exit_code"], record["killed"]), (-9, True))

    def test_deadline_kills_the_job_by_itself(self):
        self.mod.LIMIT_SECONDS = 5
        record = self.run_it()
        self.assertEqual((record["exit_code"], record["killed"]), (-9, True))
        self.assertGreaterEqual(self.ticks, 5)

    def test_log_keeps_only_the_last_256_kib(self):
        self.chunks = [b"x" * (300 * 1024) + b"end"]
        self.exit_at = 1
        self.run_it()
        data = (self.state / "output.log").read_bytes()
        self.assertEqual(len(data), 256 * 1024)
        self.assertTrue(data.endswith(b"end"))

    def test_refuses_to_run_outside_a_container(self):
        with patch.object(os, "getpid", lambda: 4242), self.assertRaises(SystemExit):
            self.mod.main()
        self.assertEqual(self.killed, 0)


if __name__ == "__main__":
    unittest.main()
