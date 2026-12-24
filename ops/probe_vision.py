"""给 OpenCode Go 上的模型各发一张图，看能不能真的看图、多久回。服务器上用宿主 venv 跑。
用法: python probe_vision.py <图片路径> [模型 ...]
key 从宿主 cmd_config.json 的 opencode 提供商源读，不打印。OpenCode Go 按厂商分接口（见 docs/go 的端点表）：
OpenAI 兼容 chat/completions、OpenAI responses、Anthropic messages。"""
import base64
import io
import json
import sys
import time

import httpx
from PIL import Image

BASE = "https://opencode.ai/inference/go"
PROTOCOL = {"gpt-6-luna": "responses", "claude-haiku-5-5": "anthropic", "qwen3.8-flash": "anthropic"}
PROMPT = "用一两句中文客观描述这张图：画面里有什么、有没有文字（有就照抄）。"

cfg = json.load(open("/opt/ling-bot/root/data/cmd_config.json", encoding="utf-8-sig"))
src = next(s for s in cfg["provider_sources"] if s["id"] == "opencode")
key = src["key"][0] if isinstance(src["key"], list) else src["key"]
headers = {"User-Agent": "Agent-Ling/1.0", "x-opencode-session": "agent-ling-probe",
           "Authorization": f"Bearer {key}", "x-api-key": key, "anthropic-version": "2023-06-01"}

img = Image.open(sys.argv[1]).convert("RGB")
img.thumbnail((1024, 1024))
buf = io.BytesIO()
img.save(buf, "JPEG", quality=85)
b64 = base64.b64encode(buf.getvalue()).decode()


def request(model):
    kind = PROTOCOL.get(model, "chat")
    if kind == "chat":
        r = httpx.post(f"{BASE}/openai/v1/chat/completions", headers=headers, timeout=120, json={
            "model": model, "max_tokens": 2000, "messages": [{"role": "user", "content": [
                {"type": "text", "text": PROMPT},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}}]}]})
        return r, lambda j: j["choices"][0]["message"]["content"]
    if kind == "responses":
        r = httpx.post(f"{BASE}/openai/v1/responses", headers=headers, timeout=120, json={
            "model": model, "max_output_tokens": 2000, "input": [{"role": "user", "content": [
                {"type": "input_text", "text": PROMPT},
                {"type": "input_image", "image_url": "data:image/jpeg;base64," + b64}]}]})
        return r, lambda j: "".join(c.get("text", "") for o in j["output"] if o.get("type") == "message" for c in o["content"])
    r = httpx.post(f"{BASE}/anthropic/v1/messages", headers=headers, timeout=120, json={
        "model": model, "max_tokens": 2000, "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}},
            {"type": "text", "text": PROMPT}]}]})
    return r, lambda j: "".join(c.get("text", "") for c in j["content"] if c.get("type") == "text")


for model in sys.argv[2:]:
    t = time.time()
    try:
        r, pick = request(model)
        out = pick(r.json()) if r.status_code == 200 else f"HTTP {r.status_code} {r.text[:200]}"
    except Exception as e:  # 探测脚本：任何失败都只打印，接着测下一个
        out = f"出错 {type(e).__name__}: {e}"
    print(f"{model}  {time.time() - t:.1f}s  {str(out).strip().replace(chr(10), ' ')[:200]}")
