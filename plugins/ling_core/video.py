"""看视频的画面和声音：ffmpeg 抽关键帧、切音频，转文字，拼截帧图，交给识图模型看。
和视频从哪来无关（现在是 B 站，以后 QQ 视频也能用）。重活都在 ffmpeg 子进程里，插件进程只碰小图（服务器内存紧）。"""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

from astrbot.core import logger
from PIL import Image, ImageDraw, ImageFont

from . import runtime, session, voice

# 转写按 30 秒切段，段首时间就是这段话的大致时间。11-07 实测 4 路并发下 1 分钟一段的主力模型常到 20 秒超时；
# 30 秒一段总耗时差不多（10 分钟音频约 48 秒），时间对得更准。
CHUNK_SECONDS = 30
heavy = asyncio.Semaphore(1)  # 下载和解码一次只做一个视频（4 核小服务器，别抢翎回消息的 CPU）


def clock(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"


def seconds_of(text: str) -> float:
    """'3:05'、'1:02:03'、'185' → 秒。"""
    value = 0.0
    for part in text.strip().split(":"):
        value = value * 60 + float(part)
    return value


async def ffmpeg(*args: str, timeout: float = 300) -> str:
    """低优先级跑 ffmpeg，返回 stderr（showinfo 的时间戳在里面）；失败抛 RuntimeError，超时抛 TimeoutError。"""
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-nostdin", "-y", *args, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE, preexec_fn=lambda: os.nice(10))
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    text = err.decode("utf-8", "replace")
    if proc.returncode:
        raise RuntimeError(text.strip().splitlines()[-1] if text.strip() else f"ffmpeg 退出码 {proc.returncode}")
    return text


async def keyframes(source: str, folder: Path, limit: float) -> list[tuple[float, str]]:
    """只解码关键帧（比逐帧快一个数量级），缩到宽 480 存 JPEG，返回 [(秒, 路径)]。
    select 兜底：解码器不支持跳帧时也只输出关键帧，不会把几万帧都写出来。"""
    folder.mkdir(parents=True, exist_ok=True)
    err = await ffmpeg("-threads", "2", "-skip_frame", "nokey", "-t", f"{limit:.0f}", "-i", source, "-an",
                       "-vf", "select='eq(pict_type,I)',scale=480:-2,showinfo", "-fps_mode", "passthrough",
                       "-q:v", "4", str(folder / "%05d.jpg"))
    times = [float(t) for t in re.findall(r"pts_time:(\d+(?:\.\d+)?)", err)]
    return list(zip(times, map(str, sorted(folder.glob("*.jpg")))))


async def audio_chunks(source: str, folder: Path, limit: float) -> list[tuple[float, str]]:
    """音轨切成 1 分钟一段的 16k 单声道 wav，返回 [(段首秒, 路径)]。"""
    folder.mkdir(parents=True, exist_ok=True)
    await ffmpeg("-t", f"{limit:.0f}", "-i", source, "-vn", "-ac", "1", "-ar", "16000", "-f", "segment",
                 "-segment_time", str(CHUNK_SECONDS), str(folder / "%03d.wav"))
    return [(n * CHUNK_SECONDS, str(p)) for n, p in enumerate(sorted(folder.glob("*.wav")))]


async def transcribe(chunks: list[tuple[float, str]]) -> list[tuple[float, str]]:
    """每段并发交给语音转文字（最多 4 路），没听出字的段丢掉。"""
    gate = asyncio.Semaphore(4)

    async def one(start, path):
        async with gate:
            return start, await voice.transcribe(path)
    return [(t, text) for t, text in await asyncio.gather(*(one(t, p) for t, p in chunks)) if text]


async def grab(source: str, at: float, path: Path, width: int, headers: str = "") -> str:
    """取 at 秒处的一帧；source 可以是本地文件，也可以是要带 Referer 的 CDN 地址（只按需读一小段）。"""
    extra = ["-headers", headers, "-rw_timeout", "15000000"] if headers else []
    await ffmpeg("-threads", "2", *extra, "-ss", f"{max(at, 0):.2f}", "-i", source, "-frames:v", "1",
                 "-vf", f"scale='min({width},iw)':-2", "-q:v", "3", str(path), timeout=60)
    return str(path)


def _dhash(path: str) -> int:
    with Image.open(path) as img:
        px = img.convert("L").resize((9, 8)).tobytes()
    return sum(1 << i for i in range(64) if px[i + i // 8] > px[i + i // 8 + 1])


def pick(frames: list, count: int) -> list:
    """全片均分成 count 段，每段挑画面变化最大的一张（多半是换镜头）；和上一张几乎一样的不要。"""
    if len(frames) <= count:
        return frames
    hashes = [_dhash(p) for _, p in frames]
    change = [64] + [(a ^ b).bit_count() for a, b in zip(hashes, hashes[1:])]
    start, end = frames[0][0], frames[-1][0] + 1e-6
    picked = []
    for k in range(count):
        lo, hi = start + (end - start) * k / count, start + (end - start) * (k + 1) / count
        inside = [i for i, (t, _) in enumerate(frames) if lo <= t < hi]
        if inside:
            best = max(inside, key=lambda i: change[i])
            if not picked or (hashes[best] ^ hashes[picked[-1]]).bit_count() > 4:
                picked.append(best)
    return [frames[i] for i in picked]


def sheet(frames: list, path: Path, columns: int = 3, cell: int = 340) -> str:
    """几张截帧拼成一张图，每格左上角写时间（分:秒）。"""
    cells = []
    for t, p in frames:
        with Image.open(p) as img:
            image = img.convert("RGB")
        image.thumbnail((cell, cell * 2))
        cells.append((t, image))
    height = max(image.height for _, image in cells)
    canvas = Image.new("RGB", (columns * cell, -(-len(cells) // columns) * height))
    draw, font = ImageDraw.Draw(canvas), ImageFont.load_default(size=max(14, cell // 16))
    for n, (t, image) in enumerate(cells):
        x, y = n % columns * cell, n // columns * height
        canvas.paste(image, (x, y))
        box = draw.textbbox((x + 4, y + 2), clock(t), font=font)
        draw.rectangle((box[0] - 3, box[1] - 2, box[2] + 3, box[3] + 2), fill="black")
        draw.text((x + 4, y + 2), clock(t), fill="yellow", font=font)
    canvas.save(path, "JPEG", quality=85)
    return str(path)


def portrait(path: str) -> bool:
    with Image.open(path) as img:
        return img.height > img.width


async def look(prompt: str, pictures: list[str], chat: str, providers: list[str] | None = None) -> str:
    """按 providers（默认 video.provider_ids，再空就用主模型）顺序让模型看图或读文字并回答，都失败返回空字符串。
    管理员 11-08：看视频只走 OpenCode Go，识图的备用里有官方模型，所以这里不退回识图那条链路。
    11-07 实测写观看笔记：同一模型不思考约 10 秒，低档思考约 45 秒，笔记质量相近。"""
    session.current.set(session.session_id(chat))
    for provider in providers or runtime.cfg["video"]["provider_ids"] or [runtime.cfg["provider_id"]]:
        try:
            resp = await runtime.context.llm_generate(chat_provider_id=provider, prompt=prompt, image_urls=pictures)
        except Exception as e:  # 一个模型失败就换下一个
            logger.warning(f"[ling_core] 视频识图失败 {provider}：{type(e).__name__} {e}")
            continue
        if resp.role != "err" and (text := resp.completion_text.strip()):
            return text
        logger.warning(f"[ling_core] 视频识图没有结果 {provider}：{resp.completion_text[:100]}")
    return ""
