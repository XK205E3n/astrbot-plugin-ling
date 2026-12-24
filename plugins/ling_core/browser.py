"""Read a page with a short-lived, isolated agent-browser session."""
import asyncio
import logging
import os
import secrets
import tempfile
from pathlib import Path
from urllib.parse import urlsplit


async def read_page(url: str, cli: str, chrome: str, describe_image, timeout: int = 45) -> tuple[str, str, str]:
    """Return title, current URL, and text; image description is used only when text is sparse."""
    target = urlsplit(url)
    if target.scheme not in {"http", "https"} or not target.hostname or target.username is not None:
        raise ValueError("Only HTTP(S) pages without embedded credentials are supported")
    session = secrets.token_hex(8)
    with tempfile.TemporaryDirectory(prefix="ling-browser-") as folder:
        screenshot = str(Path(folder) / "page.png")
        config = Path(folder) / "config.json"
        config.write_text("{}", encoding="utf-8")
        browser_env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "XDG_RUNTIME_DIR") if key in os.environ}
        browser_env["AGENT_BROWSER_SOCKET_DIR"] = str(Path(folder) / "ipc")
        base = [cli, "--session", session, "--namespace", session, "--idle-timeout", "60s",
                "--config", str(config), "--profile", str(Path(folder) / "profile"),
                "--executable-path", chrome,
                "--no-auto-dialog", "--no-webmcp"]

        async def run(*args):
            proc = await asyncio.create_subprocess_exec(*base, *args, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE, env=browser_env)
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout)
            except (TimeoutError, asyncio.CancelledError):
                proc.kill()
                await proc.wait()
                raise
            if proc.returncode:
                raise RuntimeError("agent-browser command failed")
            return out.decode(errors="replace").strip()

        try:
            await run("open", url)
            await run("wait", "--load", "load")
            title, final_url, text = await run("get", "title"), await run("get", "url"), await run("get", "text", "body")
            if len(text) < 120:
                await run("screenshot", screenshot)
                text += "\n" + await describe_image(screenshot)
            return title, final_url, text[:3000]
        finally:
            try:
                await run("close")
            except (OSError, RuntimeError, TimeoutError) as exc:
                logging.getLogger(__name__).warning("网页浏览会话关闭失败：%s", type(exc).__name__)
