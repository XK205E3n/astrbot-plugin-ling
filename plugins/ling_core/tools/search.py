"""上网搜：DeepSeek 搜索 API（P4 对比：比 Tavily 快约 6 倍、国内的近期消息更全，管理员 10-27 定用它）。
key 用宿主后台 DeepSeek 官方提供商的，配置里填那个提供商的 ID。每千次 5 元，只有搜到结果的才计费。"""
import asyncio
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import aiohttp
from astrbot.core.agent.tool import FunctionTool

from .. import runtime
from .progress import LOOKUP_FIELDS, before_lookup

URL = "https://api.deepseek.com/v1/tools/search"


def render(results: list[dict]) -> str:
    if not results:
        return "没搜到相关结果。照实说没查到，别编。"
    lines = [f"- {r['title']}（{r.get('site_name') or urlsplit(r['url']).hostname}"
             f"{'，' + r['date'][:10] if r.get('date') else ''}）{' '.join((r.get('summary') or r.get('snippet') or '').split())[:400]}\n来源：{r['url']}"
             for r in results]
    return "\n".join(lines) + "\n以上是检索摘要。要说某页原文怎么写，先用 ling_fetch_url 读那一页。核对对象和日期，只总结与问题直接相关、资料能支持的内容。对方要一句话，就只给那一句。"


@dataclass
class SearchTool(FunctionTool):
    name: str = "ling_web_search"
    description: str = ("上网搜，不到一秒，群友看不到，不用等谁让你查。遇到不认识的词、梗、人、产品、新闻，或者可能已经过时的事，就先搜再想说不说。"
                        "query 写简短的搜索词，可以用 site:、\"带引号的词\"。只填 query 就能搜，有人在等你结果时才填其他字段。")
    parameters: dict = field(default_factory=lambda: {"type": "object", "properties": {
        **LOOKUP_FIELDS,
        "query": {"type": "string", "description": "搜索词，128 字以内"}}, "required": ["query"]})

    async def call(self, context, query: str, request_msg_id: str = "", plan: str = "", remaining_seconds=None) -> str:
        # 11-08：三个字段都必填时，她随手搜一下也得当正式任务来报，没人找她时几乎不搜。
        if request_msg_id and (blocked := await before_lookup(context, request_msg_id, plan, remaining_seconds, "search")):
            return blocked
        try:
            results = await search(query)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return "这会儿没搜成。照实说暂时查不到，别编。"
        return render(results)


async def search(query: str, count: int = 6) -> list[dict]:
    """DeepSeek 搜索原始结果；网络出错原样抛出。"""
    key = runtime.context.get_provider_by_id(runtime.cfg["search_provider_id"]).get_current_key()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as http:
        async with http.post(URL, headers={"Authorization": f"Bearer {key}"}, json={"query": query[:128], "count": count}) as r:
            r.raise_for_status()
            return (await r.json())["results"]
