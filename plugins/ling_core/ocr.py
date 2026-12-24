"""图上文字：本地 PP-OCRv6 小档读图，给看图模型和回话时当数字和文字的依据。
管理员 11-08 定小档：37 张实测 154 个核对点对 151 个，中位 1.1 秒。艺术字和糊图会漏，所以只作参照，画面还是模型看。"""
from __future__ import annotations

import asyncio
from pathlib import Path

import numpy as np
from astrbot.core import logger
from PIL import Image

MAX_SIDE = 2000     # 11-08 放开到 10000 时，一张 6072×9110 吃满 7GB 被系统杀掉。长图由调用方切段再读
MAX_CHARS = 3000    # 实测 37 张最长 2539 字

_engine = None
_lock = asyncio.Lock()      # 小服务器上一次只读一张


def _read(path: str) -> list[str]:
    global _engine
    if _engine is None:
        from rapidocr import ModelType, OCRVersion, RapidOCR    # 只装在服务器上
        v6, small = OCRVersion("PP-OCRv6"), ModelType("small")
        _engine = RapidOCR(params={"Det.ocr_version": v6, "Det.model_type": small, "Rec.ocr_version": v6, "Rec.model_type": small,
                                   "Global.use_cls": False, "Global.log_level": "error",
                                   "EngineConfig.onnxruntime.intra_op_num_threads": 2})
    with Image.open(path) as img:
        rgba = img.convert("RGBA")      # 调色板 PNG 直接转数组是一堆索引值
    rgba.thumbnail((MAX_SIDE, MAX_SIDE))
    canvas = Image.new("RGB", rgba.size, "white")
    canvas.paste(rgba, mask=rgba.getchannel("A"))
    return list(_engine(np.array(canvas)[:, :, ::-1], use_cls=False).txts or [])


async def text(path: str, parts: list[str]) -> str:
    """parts 是要读的图：普通图是原图，长图是切好的段。结果存在原图旁边，图片清理时一起清掉。"""
    src = Path(path)
    saved = src.with_name(f"ocr-{src.stem}.txt")    # 不能叫 <摘要>.*，收藏工具按这个名字找原图
    if saved.exists():
        return saved.read_text("utf-8")
    try:
        async with _lock:
            lines = []
            for part in parts:
                recent = set(lines[-10:])           # 相邻段有重叠
                lines += [line for line in await asyncio.to_thread(_read, part) if line not in recent]
    except Exception as e:  # 只是参照，读不了就只靠看图
        logger.warning(f"[ling_core] OCR 失败：{type(e).__name__} {e}")
        return ""
    words = "\n".join(lines)[:MAX_CHARS]
    saved.write_text(words, "utf-8")
    return words
