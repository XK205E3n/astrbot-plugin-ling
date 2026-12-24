"""读取网页正文和 B 站公开视频信息。"""
import re
import asyncio
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urljoin

import aiohttp
import httpx
from bs4 import BeautifulSoup
from astrbot.core.agent.tool import FunctionTool
from .. import browser, runtime
from ..github_mirror import MIRRORS, is_github, original_url
from ..sandbox_io import download
from .bilibili import Bili, BiliError
from .progress import LOOKUP_FIELDS, before_lookup

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36"
MAX_BYTES = 3 * 1024 * 1024
UNAVAILABLE = "未取得可用页面内容。如需回应只说明无法读取后停止，不猜内容/原因、不向群友索要补充信息或反馈"
BROWSER_TIMEOUT = 25


def extract_page(html: str) -> tuple[str, str]:
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    for node in soup.select("script, style, nav, footer"):
        node.decompose()
    body = soup.find("article") or soup.find("main") or soup.body or soup
    return " ".join(title.split()), " ".join(body.get_text(" ", strip=True).split())[:3000]


def is_bilibili(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return host == "bilibili.com" or host.endswith(".bilibili.com")


def parse_bvid(url: str) -> str | None:
    if not is_bilibili(url):
        return None
    match = re.match(r"/video/(BV[0-9A-Za-z]{10})(?:/|$)", urlsplit(url).path)
    return match[1] if match else None


async def video_info(bvid: str) -> str:
    # 11-07 实测：服务器机房 IP 不带访客 buvid 直接请求 B 站接口返回 412，所以走看视频工具的会话。
    try:
        async with Bili(runtime.cfg["video"]["bilibili_cookie"]) as bili:
            data = await bili.api("/x/web-interface/view", {"bvid": bvid})
    except BiliError:
        return "这个视频的信息没读到，照实说暂时不太清楚。"
    minutes, seconds = divmod(data["duration"], 60)
    return (f"标题：{data['title']}\nUP 主：{data['owner']['name']}\n时长：{minutes}分{seconds}秒\n"
            f"简介：{data['desc'][:3000]}\n链接：https://www.bilibili.com/video/{bvid}\n"
            "以上是视频资料，没有观看视频内容，别把简介当成完整内容。要看内容用 ling_watch_video。")




@dataclass
class FetchTool(FunctionTool):
    name: str = "ling_fetch_url"
    description: str = "读群友发来的网页链接，了解这页说了什么。B 站视频这里只读标题、UP 主、简介和时长，要看内容用 ling_watch_video。"
    parameters: dict = field(default_factory=lambda: {"type": "object", "properties": {
        **LOOKUP_FIELDS,
        "url": {"type": "string", "description": "要看的完整网页链接"}}, "required": ["url", "request_msg_id", "plan", "remaining_seconds"]})

    async def call(self, context, url: str, request_msg_id: str = "", plan: str = "", remaining_seconds=None) -> str:
        try:
            url = original_url(url)
            parsed = urlsplit(url)
        except ValueError:
            return UNAVAILABLE
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
            return UNAVAILABLE
        if blocked := await before_lookup(context, request_msg_id, plan, remaining_seconds, "fetch"):
            return blocked
        requested_url = url
        used_github = is_github(url)
        mirrors = tuple(runtime.cfg.get("sandbox", {}).get("github_mirrors", MIRRORS))
        final_url = url
        try:
            async with aiohttp.ClientSession(headers={"User-Agent": UA},
                                             timeout=aiohttp.ClientTimeout(total=15)) as session:
                for _ in range(4):
                    if bvid := parse_bvid(url):   # 包括 b23 短链跳过来的视频页：直接读视频资料，不抓网页
                        break
                    if is_github(url):
                        used_github = True
                        data = await asyncio.wait_for(download(url, MAX_BYTES, mirrors), 25)
                        title, text = extract_page(data.decode("utf8", "replace"))
                        return f"标题：{title}\n{text}\n链接：{url}" if text else UNAVAILABLE
                    async with session.get(url, allow_redirects=False) as response:
                        if response.status in (301, 302, 303, 307, 308):
                            url = urljoin(url, response.headers["Location"])
                            continue
                        response.raise_for_status()
                        final_url = str(response.url)
                        body = bytearray()
                        while len(body) < MAX_BYTES:
                            chunk = await response.content.read(min(65536, MAX_BYTES - len(body)))
                            if not chunk:
                                break
                            body.extend(chunk)
                        html = body.decode(response.charset or "utf-8", errors="replace")
                        break
                else:
                    return UNAVAILABLE
                if bvid:
                    return await video_info(bvid)
                title, text = extract_page(html)
                if text:
                    return f"标题：{title}\n{text}\n链接：{requested_url if used_github else final_url}"
        except (aiohttp.ClientError, httpx.HTTPError, TimeoutError, ValueError):
            pass
        if used_github:
            return UNAVAILABLE
        cfg = runtime.cfg.get("browser", {})
        if not cfg.get("enabled", False):
            return UNAVAILABLE
        try:
            from .. import images

            async def describe(path):
                return await images.look(
                    "只读描述网页截图中可见的标题、文字和页面用途。若是加载页、错误页、登录页或验证页，说明没取到目标正文。不猜域名或正文。",
                    path, runtime.chat_of(context))

            title, final_url, text = await asyncio.wait_for(
                browser.read_page(url, cfg["cli_path"], cfg["chrome_path"], describe),
                BROWSER_TIMEOUT,
            )
            if not text.strip():
                return UNAVAILABLE
            return (f"浏览器当前可见页面\n标题：{title}\n{text}\n链接：{final_url}\n"
                    "只以实际可见内容为依据。若只显示加载、登录或错误提示，不能当成已读到目标正文。未读到时结束，不向群友索要补充信息或反馈。")
        except (OSError, RuntimeError, TimeoutError, ValueError):
            return UNAVAILABLE
