"""Sandbox boundaries with fake host/provider I/O. Real isolation is checked separately on Linux."""
import base64
import importlib
import importlib.util
import io
import json
import socket
import sys
import tempfile
import unittest
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from test_draw import runtime, stubs, png
with patch.dict(sys.modules, stubs):
    python_tool = importlib.import_module("ling_core.tools.python")
    architecture = importlib.import_module("ling_core.tools.architecture")
from ling_core import sandbox_io, github_mirror


class DownloadBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def test_private_literal_credentials_and_ports_are_rejected(self):
        for url in ("http://127.0.0.1/", "http://169.254.169.254/latest/", "http://10.0.0.1/",
                    "http://[::1]/", "http://[fe80::1]/", "http://224.0.0.1/",
                    "file:///etc/passwd", "https://user:pass@example.com/", "https://example.com:22/a"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                sandbox_io.public_url(url)
        self.assertEqual(sandbox_io.public_url("https://example.com/a.zip"), "https://example.com/a.zip")

    async def test_dns_cannot_mix_public_and_private_addresses(self):
        resolver = sandbox_io.PublicResolver()
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
                   (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        loop = importlib.import_module("asyncio").get_running_loop()
        with patch.object(loop, "getaddrinfo", AsyncMock(return_value=records)):
            with self.assertRaises(ValueError):
                await resolver.resolve("public-looking.example", 443)
        with patch.object(loop, "getaddrinfo", AsyncMock(return_value=records[:1])):
            result = await resolver.resolve("public-looking.example", 443)
        self.assertEqual(result[0]["host"], "8.8.8.8")

    async def test_redirect_to_private_address_does_not_make_second_request(self):
        response = NS(status=302, headers={"Location": "http://127.0.0.1/secret"})
        entry = AsyncMock()
        entry.__aenter__.return_value = response
        session = NS(get=Mock(return_value=entry))
        ctx = AsyncMock()
        ctx.__aenter__.return_value = session
        with patch.object(sandbox_io.aiohttp, "TCPConnector", return_value=Mock()), \
             patch.object(sandbox_io.aiohttp, "ClientSession", return_value=ctx):
            with self.assertRaises(ValueError):
                await sandbox_io.download("https://example.com/redirect", 100)
        session.get.assert_called_once()

    async def test_github_mirrors_never_fall_back_to_direct(self):
        url = "https://raw.githubusercontent.com/owner/project/main/sample.py"
        self.assertTrue(github_mirror.mirrored(url).startswith("https://ghfast.top/https://"))
        self.assertEqual(github_mirror.original_url("https://ghproxy.net/" + url), url)
        with self.assertRaises(ValueError):
            github_mirror.mirrored(url, "https://github.com/")
        with patch.object(sandbox_io, "_download", AsyncMock(side_effect=TimeoutError)) as fetch:
            with self.assertRaises(TimeoutError):
                await sandbox_io.download(url, 100)
        self.assertEqual([c.args[2] for c in fetch.await_args_list], list(github_mirror.MIRRORS))
        with patch.object(sandbox_io, "_download", AsyncMock()) as fetch:
            with self.assertRaises(ValueError):
                await sandbox_io.download(url, 100, ())
            fetch.assert_not_awaited()


class ToolBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from ling_core import platform
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        platform._groups["123"] = "G123"
        self.addCleanup(platform._groups.pop, "123", None)
        self.chat = "qqbot:GroupMessage:G123"
        self.message = NS(is_self=False, mentions=[], at_self=False, images=[], forward_images=[], files=[])
        self.config = {"shadow": True, "shadow_groups": [], "official": {"platform_id": "qqbot"},
                       "sandbox": {"enabled": True, "timeout_seconds": 45, "max_download_mb": 1}}
        p = patch.multiple(runtime, create=True, cfg=self.config, data_dir=self.root,
            transcript=NS(find=lambda chat, mid: self.message if chat == self.chat and mid == "req" else None),
            request_messages=ContextVar("sandbox_current", default=frozenset({"req"})))
        p.start()
        self.addCleanup(p.stop)
        dbs = python_tool.storage._dbs
        self.addCleanup(lambda: [c.close() for c in dbs.values()] and dbs.clear())   # 结果里带存档用量，会打开存档库
        self.tool = python_tool.PythonTool()

    async def test_shadow_other_target_and_stale_request_never_start_process(self):
        with patch.object(python_tool.asyncio, "create_subprocess_exec", AsyncMock()) as execute:
            self.config["shadow_groups"] = ["123"]
            self.assertIn("影子", await self.tool.call(self.chat, "print(1)", "req"))
            self.config["shadow_groups"] = []
            self.message.mentions = ["other"]
            self.assertIn("其他对象", await self.tool.call(self.chat, "print(1)", "req"))
            self.message.mentions = []
            self.assertIn("本轮", await self.tool.call(self.chat, "print(1)", "old"))
            execute.assert_not_awaited()

    async def test_failed_input_reports_download_phase_and_never_executes(self):
        with patch.object(sandbox_io, "inputs", AsyncMock(side_effect=ValueError("公网地址被拒绝"))), \
             patch.object(python_tool.asyncio, "create_subprocess_exec", AsyncMock()) as execute:
            result = json.loads(await self.tool.call(self.chat, "print(1)", "req", plan="在算"))
        self.assertEqual(result["status"], "input_failed")
        self.assertFalse(result["execution_started"])
        self.assertIn("公网", result["reason"])
        execute.assert_not_awaited()

    async def test_disable_during_download_prevents_queued_execution(self):
        async def disable(*args):
            self.tool.active = False
            return {}
        with patch.object(sandbox_io, "inputs", AsyncMock(side_effect=disable)), \
             patch.object(python_tool.asyncio, "create_subprocess_exec", AsyncMock()) as execute:
            result = await self.tool.call(self.chat, "print(1)", "req", plan="在算")
        self.assertIn("未运行", result)
        execute.assert_not_awaited()

    async def test_empty_plan_is_refused_before_anything_runs(self):
        # 管理员 11-07 定沙箱任务一定先准备好那句话；宿主不按 schema 校验，所以插件自己拦。
        with patch.object(sandbox_io, "inputs", AsyncMock()) as inputs, \
             patch.object(python_tool.asyncio, "create_subprocess_exec", AsyncMock()) as execute:
            self.assertIn("plan 不能空", await self.tool.call(self.chat, "print(1)", "req", plan="  "))
        inputs.assert_not_awaited()
        execute.assert_not_awaited()

    async def finished_with(self, status, stdout):
        response = {"runtime": "gvisor", "network": "none", "result": {"status": status, "exit_code": 1, "seconds": .1, "stdout": stdout}, "artifacts": []}
        proc = NS(returncode=0, communicate=AsyncMock(return_value=(json.dumps(response).encode(), b"")))
        with patch.object(python_tool.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)):
            return json.loads(await self.tool.call(self.chat, "print(1)", "req", plan="在算"))

    async def test_wrong_sandbox_points_her_at_long_jobs(self):
        self.config["sandbox"]["job_enabled"] = True
        for status, stdout in (("timeout", ""), ("completed", "ModuleNotFoundError: No module named 'faker'"),
                               ("completed", "socket.gaierror: [Errno -3] Temporary failure in name resolution"),
                               ("completed", "OSError: [Errno 101] Network is unreachable")):
            with self.subTest(status=status, stdout=stdout):
                self.assertIn("ling_job", (await self.finished_with(status, stdout))["hint"])
        self.assertNotIn("hint", await self.finished_with("completed", "4\n"))

    async def test_no_hint_while_long_jobs_are_off(self):
        self.assertNotIn("hint", await self.finished_with("timeout", ""))

    async def test_only_fixed_broker_receives_code_over_stdin(self):
        response = {"runtime": "gvisor", "network": "none", "result":
                    {"status": "completed", "exit_code": 0, "seconds": .1, "stdout": "4\n"}, "artifacts": []}
        proc = NS(returncode=0, communicate=AsyncMock(return_value=(json.dumps(response).encode(), b"")))
        code = "import os; print(2+2)"
        with patch.object(python_tool.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)) as execute:
            result = json.loads(await self.tool.call(self.chat, code, "req", timeout_seconds=1000, plan="在算"))
        self.assertEqual(execute.call_args.args, ("sudo", "-n", python_tool.BROKER))
        sent = json.loads(proc.communicate.call_args.args[0])
        self.assertEqual(sent["code"], code)
        self.assertEqual(sent["timeout"], 45)
        self.assertRegex(sent["chat"], r"^[0-9a-f]{16}$")                  # 执行器只拿聊天的哈希，用来挂本聊天资料
        self.assertIn("各群共用", result["archive"])
        self.assertEqual(result["stdout_untrusted"], "4\n")
        self.assertEqual(result["exit_code"], 0)

    async def test_image_import_cannot_reach_another_chat_or_host_path(self):
        with self.assertRaises(ValueError):
            await sandbox_io.inputs(runtime, "other", [], "req", 1024)
        private = self.root / "secret.txt"
        private.write_text("secret")
        self.message.images = [str(private)]
        with self.assertRaises(ValueError):
            await sandbox_io.inputs(runtime, self.chat, [], "req", 1024)
        image = self.root / "images" / "image.png"
        image.parent.mkdir()
        image.write_bytes(png())
        self.message.images = [str(image)]
        result = await sandbox_io.inputs(runtime, self.chat, [], "req", 1024)
        self.assertEqual(base64.b64decode(result["image_1"]), png())

    async def test_artifacts_are_chat_scoped_and_do_not_follow_user_paths(self):
        run_id = "a" * 32
        data = sandbox_io.save_outputs(self.root / "sandbox_results", self.chat, run_id, [
            {"name": "../../secret.png", "data": base64.b64encode(png()).decode()},
            {"name": "plot.png", "data": base64.b64encode(png()).decode()}])
        self.assertEqual(len(data), 1)
        self.assertIsNotNone(await self.tool.resolve(self.chat, run_id + "_0"))
        self.assertIsNone(await self.tool.resolve("other", run_id + "_0"))
        self.assertIsNone(await self.tool.resolve(self.chat, "../secret"))
        self.tool.active = False
        self.assertIsNone(await self.tool.resolve(self.chat, run_id + "_0"))

    async def test_architecture_allowlist_excludes_secrets_and_traversal(self):
        root = self.root / "source"
        (root / "assets").mkdir(parents=True)
        (root / "main.py").write_text("def main(): pass\n")
        (root / "assets/architecture.md").write_text("A documented architecture.")
        (root / "config.json").write_text("secret config")
        (root / "assets/persona.md").write_text("private persona")
        with patch.object(architecture, "ROOT", root):
            tool = architecture.ArchitectureTool()
            self.assertIn("def main()", await tool.call(self.chat, "main.py"))
            for name in ("../secret.txt", "/etc/passwd", "config.json", "assets/persona.md"):
                self.assertIn("不在", await tool.call(self.chat, name))


class ChatFileTests(unittest.IsolatedAsyncioTestCase):
    """群友发来的文件按消息编号进沙箱：官方附件地址会过期，收到时已存到本地；没存上的按原地址再试。"""
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cached = Path(self.tmp.name) / "files" / "cached.txt"
        self.cached.parent.mkdir()
        self.cached.write_bytes(b"a,b")
        self.messages = {}
        p = patch.multiple(runtime, create=True, cfg={"sandbox": {}}, data_dir=Path(self.tmp.name),
                           transcript=NS(find=lambda chat, mid: self.messages.get((chat, mid))))
        p.start()
        self.addCleanup(p.stop)

    def file(self, chat, mid, name, fid):
        self.messages[(chat, mid)] = NS(files=[{"name": name, "size": 3, "id": fid}], images=[], forward_images=[])

    async def test_cached_file_lands_in_input_under_a_safe_name(self):
        chat = "qqbot:GroupMessage:123"
        for mid, name in (("f1", "data.csv"), ("f2", "报表.xlsx"), ("f3", "说明")):
            self.file(chat, mid, name, str(self.cached))
        with patch.object(sandbox_io, "_download", AsyncMock(return_value=b"a,b")) as fetch:
            result = await sandbox_io.inputs(runtime, chat, [], "f1, f2,f3", 1024)
        self.assertEqual(list(result), ["data.csv", "file_2.xlsx", "file_3"])
        self.assertEqual(base64.b64decode(result["data.csv"]), b"a,b")
        fetch.assert_not_awaited()

    async def test_uncached_file_downloads_from_original_url(self):
        chat = "qqbot:FriendMessage:42"
        self.file(chat, "f1", "a.txt", "https://example.com/a.txt")
        with patch.object(sandbox_io, "_download", AsyncMock(return_value=b"x")) as fetch,                 patch.object(sandbox_io, "chat_image", AsyncMock(return_value=b"img")):
            result = await sandbox_io.inputs(runtime, chat, [], "pic#1,f1", 1024)
        self.assertEqual(list(result), ["image_1", "a.txt"])
        fetch.assert_awaited_once_with("https://example.com/a.txt", 1024, "", any_port=True)

    async def test_missing_cache_or_other_chat_tells_her_to_ask_again(self):
        chat = "qqbot:GroupMessage:123"
        self.file(chat, "f1", "a.txt", str(self.cached.with_name("gone.txt")))   # 缓存被清了
        self.file(chat, "f2", "b.txt", "/etc/passwd")                              # 不在缓存目录里
        for mid in ("f1", "f2"):
            with self.subTest(mid=mid), patch.object(sandbox_io, "_download", AsyncMock()) as fetch:
                with self.assertRaisesRegex(ValueError, "重发"):
                    await sandbox_io.inputs(runtime, chat, [], mid, 1024)
                fetch.assert_not_awaited()
        self.file(chat, "f3", "big.txt", str(self.cached))
        with self.assertRaisesRegex(ValueError, "上限"):
            await sandbox_io.inputs(runtime, chat, [], "f3", 2)
        with self.assertRaises(ValueError):
            await sandbox_io.inputs(runtime, "qqbot:GroupMessage:999", [], "f1", 1024)

    async def test_count_total_and_duplicate_limits_still_hold(self):
        chat = "qqbot:GroupMessage:123"
        for mid in ("f1", "f2", "f3", "f4"):
            self.file(chat, mid, "same.txt", "https://example.com/" + mid)
        with patch.object(sandbox_io, "_download", AsyncMock(return_value=b"x")):
            with self.assertRaisesRegex(ValueError, "最多读3个"):
                await sandbox_io.inputs(runtime, chat, [], "f1,f2,f3,f4", 1024)
            with self.assertRaisesRegex(ValueError, "重名"):
                await sandbox_io.inputs(runtime, chat, [], "f1,f2", 1024)
        self.file(chat, "f2", "other.txt", "https://example.com/f2")
        with patch.object(sandbox_io, "_download", AsyncMock(return_value=b"x" * (17 * 1024 * 1024))):
            with self.assertRaisesRegex(ValueError, "32MB"):
                await sandbox_io.inputs(runtime, chat, [], "f1,f2", 1024)

    def test_only_qq_file_links_may_use_other_ports(self):
        with self.assertRaises(ValueError):
            sandbox_io.public_url("http://183.47.100.1:8080/a")
        self.assertEqual(sandbox_io.public_url("http://183.47.100.1:8080/a", True), "http://183.47.100.1:8080/a")
        with self.assertRaises(ValueError):
            sandbox_io.public_url("http://127.0.0.1:8080/a", True)


class BrokerContractTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "ops/sandbox/execute.py"
        spec = importlib.util.spec_from_file_location("sandbox_broker_test", path)
        self.module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"fcntl": Mock(), "resource": Mock()}):
            spec.loader.exec_module(self.module)

    def test_privileged_boundary_rejects_host_options_and_unbounded_jobs(self):
        valid = {"code": "print(1)", "files": {}, "timeout": 1, "chat": "0123456789abcdef"}
        self.module.validate(valid)
        for bad in ([], {**valid, "mount": "/"}, {**valid, "timeout": 61}, {**valid, "timeout": True},
                    {**valid, "files": {"../../x": ""}}, {**valid, "code": "a" * 32769},
                    {k: v for k, v in valid.items() if k != "chat"}, {**valid, "chat": "../../etc"},
                    {**valid, "chat": "0123456789ABCDEF"}):
            with self.subTest(bad_type=type(bad).__name__), self.assertRaises(ValueError):
                self.module.validate(bad)

    def test_archive_mounts_only_real_directories_inside_the_archive(self):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as outside, \
                patch.object(self.module, "ARCHIVE", temp):
            Path(temp, "common").mkdir()
            self.assertEqual(self.module.archive("common"), str(Path(temp, "common").resolve()))
            self.assertEqual(self.module.archive("chats/0123456789abcdef"), self.module.EMPTY)
            self.assertEqual(self.module.archive("../"), self.module.EMPTY)
            Path(temp, "chats").mkdir()
            try:
                Path(temp, "chats/fedcba9876543210").symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("这台机器不让建符号链接")
            self.assertEqual(self.module.archive("chats/fedcba9876543210"), self.module.EMPTY)   # 链接出存档区的不挂

    def test_runtime_is_fixed_and_cleanup_runs_after_failure(self):
        mod = self.module
        image = "sha256:" + "a" * 64
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for sub in ("common", "chats/0123456789abcdef", "chats/ffffffffffffffff"):
            Path(temp.name, sub).mkdir(parents=True)
        with patch.object(mod, "ARCHIVE", temp.name), \
             patch.object(mod.Path, "read_text", return_value=json.dumps({"image": image})), \
             patch.object(mod, "invoke", side_effect=[b"container", RuntimeError("exec failed")]) as invoke, \
             patch.object(mod.subprocess, "run", return_value=NS(returncode=0)) as cleanup:
            with self.assertRaises(RuntimeError):
                mod.run({"code": "print(1)", "files": {}, "timeout": 1, "chat": "0123456789abcdef"})
        args = invoke.call_args_list[0].args[0]
        for flag in ("--runtime=ling-runsc", "--network=none", "--read-only", "--cap-drop=ALL",
                     "--user=65534:65534", "--memory=768m", "--pids-limit=64", "--cpus=1"):
            self.assertIn(flag, args)
        mounts = [args[i + 1] for i, a in enumerate(args) if a == "--mount"]
        root = Path(temp.name).resolve()
        self.assertEqual(mounts, [f"type=bind,source={root / 'common'},target=/work/keep/common,readonly",
                                  f"type=bind,source={root / 'chats/0123456789abcdef'},target=/work/keep/chat,readonly"])
        self.assertNotIn("--privileged", args)
        self.assertNotIn("-v", args)
        self.assertEqual(cleanup.call_args.args[0][1:3], ["rm", "-f"])
