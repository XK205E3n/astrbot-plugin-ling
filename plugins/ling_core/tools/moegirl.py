"""萌娘百科精确词条、候选和五分钟摘要缓存。"""
import time
from dataclasses import dataclass, field
from urllib.parse import quote

import aiohttp
from bs4 import BeautifulSoup
from astrbot.core.agent.tool import FunctionTool

from .fetch import UA
from .progress import LOOKUP_FIELDS, before_lookup

API = "https://zh.moegirl.org.cn/api.php"
TIMEOUT = 10
CACHE_TTL = 300
MAX_CANDIDATES = 5


def page_url(title: str) -> str:
    return "https://zh.moegirl.org.cn/" + quote(title.replace(" ", "_"), safe="/:")


def select_candidates(query: str, candidates: list[dict]) -> tuple[dict | None, list[dict]]:
    exact = next((page for page in candidates if page["title"] == query), None)
    return exact, candidates[:MAX_CANDIDATES]


def extract_summary(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.select("script, style, nav, footer, .navbox, .toc, .mw-editsection"):
        node.decompose()
    body = soup.select_one(".mw-parser-output") or soup
    info = body.select_one(".infobox, .infotemplate, .moe-infobox")
    basic = " ".join(info.get_text(" ", strip=True).split())[:600] if info else ""
    if info:
        info.decompose()
    paragraphs = []
    for node in body.find_all(["p", "h2"], recursive=False):
        if node.name == "h2":
            break
        text = " ".join(node.get_text(" ", strip=True).split())
        if text:
            paragraphs.append(text)
        if len(paragraphs) == 4:
            break
    intro = "\n".join(paragraphs)[:1500 - len(basic) - bool(basic)]
    return "\n".join(part for part in (intro, basic) if part)


async def request_json(session, **params):
    async with session.get(API, params={"format": "json", **params}) as response:
        response.raise_for_status()
        return await response.json()


async def search(session, query: str) -> list[dict]:
    try:
        payload = await request_json(session, action="query", generator="search", gsrsearch=query,
                                     gsrlimit=MAX_CANDIDATES, gsrnamespace=0, prop="info", inprop="url")
        pages = payload.get("query", {}).get("pages", {})
        if pages:
            return sorted(pages.values(), key=lambda page: page.get("index", 0))
    except (aiohttp.ClientError, TimeoutError, ValueError):
        pass  # 旧插件的 generator 搜索失败后改用 opensearch。
    payload = await request_json(session, action="opensearch", search=query,
                                 limit=MAX_CANDIDATES, namespace=0)
    if isinstance(payload, dict):
        raise ValueError(payload["error"]["info"])
    return [{"title": title, "fullurl": url} for title, url in zip(payload[1], payload[3])]


async def lookup(session, query: str) -> str:
    payload = await request_json(session, action="parse", page=query, prop="text", redirects=1)
    if "error" in payload:
        if payload["error"]["code"] != "missingtitle":
            raise ValueError(payload["error"]["info"])
        exact, candidates = select_candidates(query, await search(session, query))
        if not candidates:
            return "萌娘百科没查到，照实说不太清楚，别编设定。"
        if not exact:
            links = "\n".join(f"{page['title']}：{page_url(page['title'])}" for page in candidates)
            return f"没找到同名词条，可能是下面这些。先确认指的是哪一个：\n{links}"
        payload = await request_json(session, action="parse", page=exact["title"], prop="text", redirects=1)
        if "error" in payload:
            raise ValueError(payload["error"]["info"])
    page = payload["parse"]
    summary = extract_summary(page["text"]["*"])
    if not summary:
        summary = "这页没读到摘要，照实说不太清楚，别编设定。"
    return f"词条：{page['title']}\n{summary}\n链接：{page_url(page['title'])}"




@dataclass
class MoegirlTool(FunctionTool):
    name: str = "ling_moegirl"
    description: str = "查萌娘百科里的角色、主播、作品设定和网络梗，二次元和梗先查这里。query 填词条标题或关键词。有歧义时先看候选。只填 query 就能查。"
    parameters: dict = field(default_factory=lambda: {"type": "object", "properties": {
        **LOOKUP_FIELDS,
        "query": {"type": "string", "description": "词条标题或关键词，不要带提问句式"}}, "required": ["query"]})
    cache: dict = field(default_factory=dict, init=False, repr=False)

    async def call(self, context, query: str, request_msg_id: str = "", plan: str = "", remaining_seconds=None) -> str:
        query = query.strip()
        now = time.monotonic()
        self.cache = {key: entry for key, entry in self.cache.items() if now - entry[0] < CACHE_TTL}
        if query in self.cache:
            return self.cache[query][1]
        if request_msg_id and (blocked := await before_lookup(context, request_msg_id, plan, remaining_seconds, "moegirl")):
            return blocked
        try:
            async with aiohttp.ClientSession(headers={"User-Agent": UA},
                                             timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as session:
                result = await lookup(session, query)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return "这次没查到萌娘百科，照实说暂时不太清楚，别编设定。"
        self.cache[query] = (time.monotonic(), result)
        return result
