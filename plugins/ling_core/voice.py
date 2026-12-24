"""群友的语音：转成文字写进记录，翎才“听得到”（管理员 10-27 定）。
按配置顺序试宿主里的语音转文字提供商：主力 XingChenASR V3.2-Ultra（硅基流动免费，60 多种方言），失败用后备 SenseVoiceSmall。
宿主的语音转文字会把 QQ 的 silk 语音先转成 wav，这里不用管格式。"""
from __future__ import annotations

import asyncio

from astrbot.core import logger

from . import runtime

TIMEOUT = 20


async def transcribe(audio: str) -> str:
    """返回识别出的文字；都失败或没配就返回空字符串。"""
    if not runtime.cfg.get("stt_enabled", True):
        return ""
    for provider_id in runtime.cfg["stt_provider_ids"]:
        provider = runtime.context.get_provider_by_id(provider_id)
        if provider is None:
            continue
        try:
            text = (await asyncio.wait_for(provider.get_text(audio), TIMEOUT)).strip()
        except Exception as e:  # 一个模型失败就换下一个
            logger.warning(f"[ling_core] 语音转文字失败 {provider_id}：{type(e).__name__} {e}")
            continue
        if text:
            return text
    return ""
