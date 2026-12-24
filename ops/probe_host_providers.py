"""用宿主自己的提供商代码（和插件实际调用同一条路）给各模型发一张图。服务器上用宿主 venv、在 root 目录下跑：
cd /opt/ling-bot/root && ASTRBOT_ROOT=$PWD ../.venv/bin/python ../ops/probe_host_providers.py <图片> <提供商ID> ...
提供商 ID 形如 opencode/deepseek-v4.1-flash、anthropic/claude-haiku-5-5。key 只在进程内用，不打印。"""
import asyncio
import json
import sys
import time

from astrbot.core.provider.sources.anthropic_source import ProviderAnthropic
from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

cfg = json.load(open("data/cmd_config.json", encoding="utf-8-sig"))
sources = {s["id"]: s for s in cfg["provider_sources"]}
models = {p["id"]: p for p in cfg["provider"]}
PROMPT = "用一两句中文客观描述这张图：画面里有什么、有没有文字（有就照抄）。"


async def main(image, ids):
    for pid in ids:
        merged = {**sources[models[pid]["provider_source_id"]], **models[pid], "id": pid}
        cls = ProviderAnthropic if merged["type"].startswith("anthropic") else ProviderOpenAIOfficial
        prov = cls(merged, cfg["provider_settings"])
        t = time.time()
        try:
            resp = await prov.text_chat(prompt=PROMPT, image_urls=[image], session_id="agent-ling-probe")
            out = f"[{resp.role}] {resp.completion_text}"
        except Exception as e:  # 探测脚本：任何失败都打印，接着测下一个
            out = f"出错 {type(e).__name__}: {str(e)[:200]}"
        print(f"{pid}  {time.time() - t:.1f}s  {out.strip().replace(chr(10), ' ')[:200]}")


asyncio.run(main(sys.argv[1], sys.argv[2:]))
