"""Exercise AstrBot's actual tool registry and persisted switch API with isolated storage."""
import os
import subprocess
import sys
import unittest
from pathlib import Path


class NativeToolSwitchTests(unittest.TestCase):
    def test_native_registry_switches_in_clean_subprocess(self):
        env = {**os.environ, "LING_NATIVE_SWITCH_CHILD": "1", "PYTHONUTF8": "1"}
        result = subprocess.run([sys.executable, str(Path(__file__).resolve())],
            cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True,
            text=True, encoding="utf8", timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 4 tests", result.stderr)


if os.environ.get("LING_NATIVE_SWITCH_CHILD"):
    import asyncio
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock, Mock, patch
    from contextlib import ExitStack
    import astrbot.api
    from astrbot.core import sp
    from astrbot.core.star.context import Context
    from astrbot.core.provider.func_tool_manager import FunctionToolManager
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
    from ling_core import main, runtime
    from ling_core.voice import transcribe
    from ling_core.memory.service import Memory

    class RegisteredSwitchTests(unittest.IsolatedAsyncioTestCase):
        async def asyncSetUp(self):
            self.manager = FunctionToolManager()
            self.context = Context.__new__(Context)
            self.context.provider_manager = NS(llm_tools=self.manager)
            self.context.platform_manager = NS(platform_insts=[])
            self.bot = main.Main.__new__(main.Main)
            self.bot.tasks = set()
            self.bot.context = self.context
            self.bot.cfg = {"host_tools": []}
            self.stored = []
            async def get(*a, **kw): return list(self.stored)
            async def put(scope, scope_id, key, value): self.stored[:] = value
            self.stack = ExitStack()
            self.addCleanup(self.stack.close)
            self.stack.enter_context(patch.object(sp, "get_async", side_effect=get))
            self.stack.enter_context(patch.object(sp, "put_async", side_effect=put))
            self.stack.enter_context(patch.object(main.legacy_match, "scan_all"))
            for tool in (main.tools.gallery, main.tools.sticker, main.tools.remember, main.tools.draw, main.tools.recall):
                self.stack.enter_context(patch.object(tool, "start"))
            await self.bot.initialize()

        async def test_registered_tools_disable_and_reload_without_losing_choice(self):
            tool = main.tools.draw
            self.assertIs(self.manager.get_func("ling_draw"), tool)
            self.assertIn(tool, self.bot._tools().tools)
            self.assertTrue(await self.context.deactivate_llm_tool_async("ling_draw"))
            self.assertNotIn(tool, self.bot._tools().tools)
            self.assertIn("ling_draw", self.stored)
            await self.bot.initialize()
            self.assertFalse(tool.active)
            self.assertIn("停用", await tool.call("unused"))
            self.assertIsNone(await tool.resolve("unused", "unused"))
            self.assertTrue(await self.context.activate_llm_tool_async("ling_draw"))
            self.assertIn(tool, self.bot._tools().tools)
            self.assertNotIn("ling_draw", self.stored)
            # All registered tool names are unique, including after config reload.
            self.assertEqual(len(self.manager.func_list), len(main.tools.ALL))

        async def test_reload_after_boot_opens_the_background_loops_again(self):
            self.bot.start = AsyncMock()
            await self.bot.initialize()
            self.bot.start.assert_not_awaited()     # 启动时平台还没加载，等宿主发“加载完成”
            self.context.platform_manager.platform_insts.append(NS())
            await self.bot.initialize()
            self.bot.start.assert_awaited_once()    # 后台存配置只重载插件，宿主不会再发那个事件

        async def test_plugin_reload_cancels_background_work_and_timers(self):
            self.bot.chats = {"g": main.Chat()}
            timer = asyncio.get_running_loop().call_later(60, lambda: None)
            self.bot.chats["g"].timer = timer
            task = self.bot._spawn(asyncio.sleep(60))
            for tool in (main.tools.gallery, main.tools.sticker, main.tools.remember):
                self.stack.enter_context(patch.object(tool, "close"))
            for tool in (main.tools.draw, main.tools.recall):
                self.stack.enter_context(patch.object(tool, "close", AsyncMock()))
            await self.bot.terminate()
            self.assertTrue(timer.cancelled())
            self.assertTrue(task.cancelled())
            self.assertFalse(self.bot.tasks)

        async def test_background_switches_stop_calls_and_preserve_memory(self):
            with patch.object(runtime, "cfg", {"stt_enabled": False}), patch.object(runtime, "context", Mock()) as ctx:
                self.assertEqual(await transcribe("unread-file"), "")
                ctx.get_provider_by_id.assert_not_called()
            memory = Memory.__new__(Memory)
            memory._backfill = AsyncMock()
            memory._digest = AsyncMock()
            with patch.object(runtime, "cfg", {"memory": {"write_enabled": False}}):
                await memory.tick()
            memory._backfill.assert_not_awaited()
            memory._digest.assert_not_awaited()

    if __name__ == "__main__":
        result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(RegisteredSwitchTests))
        raise SystemExit(not result.wasSuccessful())
elif __name__ == "__main__":
    unittest.main()
