"""架构与自身环境只读自查测试：管理员在群里或私聊可查人设/提示词/环境/日志/本聊天轮次且强制脱敏，非管理员拒绝。"""
import numpy  # noqa: F401
import importlib
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from ling_core import grounding, platform, prompt  # noqa: F401  必须在 patch.dict(sys.modules) 之前导入，防止只留模块属性丢失 sys.modules 键
from ling_core.transcript import Msg, Transcript
from test_draw import runtime, stubs

with patch.dict("sys.modules", stubs):
    arch = importlib.import_module("ling_core.tools.architecture")

GROUP_OID = "BBBB1111222233334444555566667777"
OWNER_OID = "AAAA1111222233334444555566667777"
OTHER_OID = "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
GROUP_CHAT = f"qqbot:GroupMessage:{GROUP_OID}"
OTHER_CHAT = "qqbot:GroupMessage:OTHER_GROUP"
PRIVATE_CHAT = f"qqbot:FriendMessage:{OWNER_OID}"


class ArchitectureAdminTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        data = self.base / "data"
        self.data_dir = data / "plugin_data/ling_core"
        self.data_dir.mkdir(parents=True)
        (data / "cmd_config.json").write_text(json.dumps({
            "provider": [{"id": "opencode/deepseek-v4.1-flash", "model": "deepseek-v4.1-flash",
                          "provider_source_id": "OpenCode Go", "custom_extra_body": {"reasoning_effort": "max"}, "enable": True}],
            "provider_sources": [{"id": "OpenCode Go", "api_base": "https://secret-internal.test/v1",
                                  "timeout": 150, "key": ["sk-topsecretkey123"], "enable": True}],
            "platform": [{"id": "qqbot", "type": "qq_official", "enable": True,
                          "appid": "102999999", "secret": "qqbot-secret-xyz"}],
        }), encoding="utf-8-sig")

        self.transcript = Transcript(self.data_dir / "transcript.db")
        self.addCleanup(self.transcript.db.close)
        with closing(sqlite3.connect(self.data_dir / "turns.db")) as tdb, tdb:
            tdb.execute("create table turns (chat text, started real, data text)")
            now = time.time()
            tdb.executemany("insert into turns values (?,?,?)", [
                (GROUP_CHAT, now - 30, json.dumps({
                    "pipeline_version": "v3.56", "model": "deepseek", "seconds": 2.1, "shadow": False,
                    "reason": "群里刚有了新消息。http://203.0.113.42:8080",
                    "tools": [{"tool": "ling_sticker", "args": {"intent": "无语"}, "stage": "returned", "seconds": 0.01, "is_error": False}],
                    "raw": "测试原稿", "segments": [["m1", ["测试发送"]]], "delivery": {"status": "finished", "media_unavailable": 0},
                }, ensure_ascii=False)),
                (OTHER_CHAT, now - 10, json.dumps({
                    "pipeline_version": "v3.56", "model": "deepseek", "seconds": 1.0, "shadow": False,
                    "reason": "别的群隐私内容", "raw": "绝对不能跨群泄露的话", "segments": [["m2", ["保密"]]],
                }, ensure_ascii=False)),
            ])

        self.src_root = self.base / "plugin_src"
        (self.src_root / "assets").mkdir(parents=True)
        (self.src_root / "main.py").write_text("def run():\n    return 'ok'\n", encoding="utf-8")
        (self.src_root / "assets/architecture.md").write_text("# 架构\n", encoding="utf-8")
        (self.src_root / "assets/changelog.md").write_text("- v3.56 test\n", encoding="utf-8")
        (self.src_root / "assets/persona.md").write_text("仓库版人设正文\n第2行", encoding="utf-8")
        (self.src_root / "_conf_schema.json").write_text('{"talk_value": {"default": 0.2}}', encoding="utf-8")
        (self.src_root / "secret_outside.txt").write_text("never", encoding="utf-8")

        platform.init(self.data_dir)
        platform.bind_user(OWNER_OID, "100000001")
        self.addCleanup(platform._users.clear)

        self.cfg = {
            "persona_id": "ling",
            "owner_qq": ["100000001"],
            "official": {"platform_id": "qqbot"},
            "sandbox": {"enabled": True, "job_enabled": False},
            "browser": {"cli_path": "/home/alice/ling-bot/browser/bin/agent-browser"},
            "draw": {"api_key": "draw-secret-999", "model": "gpt-image"},
            "video": {"bilibili_cookie": "SESSDATA=mycookie123456; bili_jct=abc12345"},
            "host_tools": [],
        }
        self.req_ids = ContextVar("arch_req", default=frozenset())
        self.sys_prompt_var = ContextVar("arch_sys", default="完整系统提示词快照含 203.0.113.42 与 Bearer tok_abcdef123")
        pm = NS(get_persona=AsyncMock(return_value=NS(system_prompt="实时宿主生效人设正文\n第二行")))
        self.ctx = NS(persona_manager=pm)
        p = patch.multiple(runtime, create=True, cfg=self.cfg, data_dir=self.data_dir,
                           transcript=self.transcript, request_messages=self.req_ids,
                           current_system_prompt=self.sys_prompt_var, context=self.ctx,
                           chat_of=lambda c: c)
        p.start()
        self.addCleanup(p.stop)
        self.tool = arch.ArchitectureTool()

    def _msg(self, chat: str, mid: str, uid: str, active: bool = True):
        self.transcript.add(Msg(chat=chat, msg_id=mid, time=time.time(), user_id=uid, name="用户", text="查一下"))
        if active:
            self.req_ids.set(frozenset({mid}))

    async def test_non_admin_and_stale_requests_cannot_read_private_sections_or_persona_file(self):
        self._msg(GROUP_CHAT, "m-other", OTHER_OID, active=True)
        with patch.object(arch, "ROOT", self.src_root):
            self.assertIn("def run()", await self.tool.call(GROUP_CHAT, path="main.py"))
            for sec in ("persona", "prompts", "env", "logs", "turns"):
                res = await self.tool.call(GROUP_CHAT, section=sec, request_msg_id="m-other")
                self.assertIn("只有管理员", res)
            self.assertIn("不在", await self.tool.call(GROUP_CHAT, path="assets/persona.md", request_msg_id="m-other"))
            # 管理员旧消息（未在本轮 request_messages 中）也不放行
            self._msg(GROUP_CHAT, "m-old-owner", OWNER_OID, active=False)
            self.req_ids.set(frozenset({"m-other"}))
            self.assertIn("只有管理员", await self.tool.call(GROUP_CHAT, section="persona", request_msg_id="m-old-owner"))

    async def test_admin_in_group_and_private_can_read_persona_prompts_env_turns_and_logs_safely(self):
        self._msg(GROUP_CHAT, "m-owner", OWNER_OID, active=True)
        with patch.object(arch, "ROOT", self.src_root):
            # 1. 读取 live persona 与 repo assets/persona.md
            persona_res = json.loads(await self.tool.call(GROUP_CHAT, section="persona", request_msg_id="m-owner"))
            self.assertEqual(persona_res["source"], "persona_manager")
            self.assertIn("实时宿主生效人设正文", persona_res["content"])
            self.assertFalse(persona_res["matches_repo_file"])

            file_res = json.loads(await self.tool.call(GROUP_CHAT, path="assets/persona.md", request_msg_id="m-owner"))
            self.assertIn("仓库版人设正文", file_res["content"])
            self.assertIn("不在", await self.tool.call(GROUP_CHAT, path="../secret.txt", request_msg_id="m-owner"))
            self.assertIn("不在", await self.tool.call(GROUP_CHAT, path="secret_outside.txt", request_msg_id="m-owner"))

            # 2. prompts 汇总与 system_prompt 脱敏
            prompts_summary = json.loads(await self.tool.call(GROUP_CHAT, section="prompts", request_msg_id="m-owner"))
            self.assertIn("实时宿主生效人设正文", prompts_summary["persona"])
            self.assertIn("before_speaking", prompts_summary["sections"])
            sys_res = json.loads(await self.tool.call(GROUP_CHAT, section="prompts", part="system_prompt", request_msg_id="m-owner"))
            self.assertIn("<server-ip>", sys_res["content"])
            self.assertIn("Bearer ***", sys_res["content"])
            self.assertNotIn("203.0.113.42", sys_res["content"])
            self.assertNotIn("tok_abcdef123", sys_res["content"])

            # 3. env 脱敏配置与模型参数
            env_text = await self.tool.call(GROUP_CHAT, section="env", request_msg_id="m-owner")
            self.assertNotIn("draw-secret-999", env_text)
            self.assertNotIn("mycookie123456", env_text)
            self.assertNotIn("sk-topsecretkey123", env_text)
            self.assertNotIn("secret-internal.test", env_text)
            self.assertNotIn("102999999", env_text)
            self.assertNotIn("qqbot-secret-xyz", env_text)
            self.assertNotIn("/home/alice", env_text)
            self.assertIn("~/ling-bot/browser", env_text)
            self.assertIn("deepseek-v4.1-flash", env_text)

            # 4. turns 只看当前聊天，绝不泄露其他群
            turns_text = await self.tool.call(GROUP_CHAT, section="turns", request_msg_id="m-owner")
            self.assertIn("测试原稿", turns_text)
            self.assertIn("http://<server-ip>", turns_text)
            self.assertNotIn("203.0.113.42", turns_text)
            self.assertNotIn("8080", turns_text)
            self.assertNotIn("绝对不能跨群泄露的话", turns_text)

            # 5. logs 脱敏
            fake_proc = NS(communicate=AsyncMock(return_value=(
                b"2026-11-27T21:30:00 [WARN] call 203.0.113.42 /home/alice/ling-bot Bearer token123456\n"
                b"2026-11-27T21:30:01 [INFO] QQBot app_tok_987654 ok\n", b"")))
            with patch.object(arch.asyncio, "create_subprocess_exec", AsyncMock(return_value=fake_proc)):
                logs_text = await self.tool.call(GROUP_CHAT, section="logs", request_msg_id="m-owner")
            self.assertIn("<server-ip>", logs_text)
            self.assertIn("~/ling-bot", logs_text)
            self.assertIn("Bearer ***", logs_text)
            self.assertIn("QQBot ***", logs_text)
            self.assertNotIn("203.0.113.42", logs_text)
            self.assertNotIn("token123456", logs_text)
            self.assertNotIn("app_tok_987654", logs_text)

            # 6. 私聊管理员同样可用
            self._msg(PRIVATE_CHAT, "m-priv", OWNER_OID, active=True)
            priv_persona = json.loads(await self.tool.call(PRIVATE_CHAT, section="persona", request_msg_id="m-priv"))
            self.assertIn("实时宿主生效人设正文", priv_persona["content"])

    def test_architecture_tool_description_passes_speech_hygiene(self):
        desc = self.tool.description
        for bad in ("；", ";", "——", "暖场"):
            self.assertNotIn(bad, desc)
        self.assertFalse(grounding._has_wording(desc))


if __name__ == "__main__":
    unittest.main()
