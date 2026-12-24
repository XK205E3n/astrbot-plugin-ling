"""Images API：纯文字走 generations，带图走 edits。"""
from __future__ import annotations

import asyncio
import base64
import io
import json
from dataclasses import dataclass, field

import httpx
from PIL import Image

SIZES = ("1024x1024", "1536x1024", "1024x1536")
STILL = ("PNG", "JPEG", "WEBP")
MAX_IMAGE_BYTES = 40 * 1024 * 1024
MAX_RESPONSE_BYTES = 80 * 1024 * 1024
POLICY_WORDS = ("content_policy", "content policy", "safety", "moderation", "policy_violation", "sensitive", "nsfw",
                "inappropriate", "违规", "违禁", "违反", "内容政策", "敏感", "审核")


class DrawError(Exception):
    def __init__(self, code: str, *, rejected=False):
        self.code, self.rejected = code, rejected
        super().__init__(code)


@dataclass(frozen=True)
class ImageResult:
    data: bytes = field(repr=False)
    mime: str
    width: int
    height: int


def is_policy_rejection(text: str) -> bool:
    return any(word in text.lower() for word in POLICY_WORDS)


def inspect_image(data: bytes, formats=STILL) -> tuple[str, int, int]:
    if len(data) > MAX_IMAGE_BYTES:
        raise DrawError("图片超过 40MB")
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.format not in formats or im.width * im.height > 20_000_000:
                raise DrawError("图片格式或像素太大")
            info = (Image.MIME[im.format], im.width, im.height)
            im.verify()
            return info
    except (OSError, ValueError, Image.DecompressionBombError):
        raise DrawError("图片打不开") from None


def to_reference(data: bytes) -> bytes:
    try:
        inspect_image(data)
        return data
    except DrawError:
        pass
    # 10-19 H 轮：4200x6000 原图让整单失败；超大图缩到长边 4096，动图取第一帧。
    try:
        with Image.open(io.BytesIO(data)) as im:
            frame = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
            if max(frame.size) > 4096 or len(data) > MAX_IMAGE_BYTES:
                frame.thumbnail((4096, 4096), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            frame.save(out, "PNG" if frame.mode == "RGBA" else "JPEG", quality=92)
    except (OSError, ValueError, Image.DecompressionBombError):
        raise DrawError("参考图打不开，请对方换一张") from None
    inspect_image(out.getvalue())
    return out.getvalue()


def shrink_for_chat(result: ImageResult) -> ImageResult:
    # 10-19：超过 10MB 的 PNG 发 QQ 会失败，转 JPEG，保留像素。动图转了就不动了，不碰。
    if len(result.data) <= 10 * 1024 * 1024 or result.mime == "image/gif":
        return result
    with Image.open(io.BytesIO(result.data)) as im:
        out = io.BytesIO()
        im.convert("RGB").save(out, "JPEG", quality=93)
    return ImageResult(out.getvalue(), "image/jpeg", result.width, result.height)


class ImagesProvider:
    def __init__(self, base_url, api_key, *, model, timeout=180, transport=None):
        self.model, self.timeout = model, timeout
        self.client = httpx.AsyncClient(base_url=base_url.rstrip("/") + "/", timeout=httpx.Timeout(timeout, connect=10),
                                        headers={"Authorization": "Bearer " + api_key}, trust_env=False, transport=transport)

    async def close(self):
        await self.client.aclose()

    async def generate(self, prompt, size, references=(), quality="medium", timeout=None, animated=False) -> ImageResult:
        # 11-10 实测中转站 gpt-image-2.6-flare：gif 带不带参考图都能出，固定 9 帧、每帧 0.18 秒，边长 400 多像素，约一分钟。
        limit = timeout or self.timeout
        fields = dict(model=self.model, prompt=prompt, n=1, size=size, quality=quality, output_format="gif" if animated else "png")
        files = []
        for i, data in enumerate(references):
            mime, _, _ = inspect_image(data)
            ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}[mime]
            files.append(("image" if len(references) == 1 else "image[]", (f"reference-{i}.{ext}", data, mime)))
        try:
            async with asyncio.timeout(limit):
                kwargs = {"data": fields, "files": files} if files else {"json": fields}
                async with self.client.stream("POST", "images/edits" if files else "images/generations",
                                              timeout=httpx.Timeout(limit, connect=10), **kwargs) as response:
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise DrawError("画出的图太大")
                    if response.status_code != 200:
                        raise DrawError(f"http_{response.status_code}", rejected=is_policy_rejection(body.decode("utf-8", "replace")))
                payload = json.loads(body)
                if payload.get("error"):
                    raise DrawError("画图未完成", rejected=is_policy_rejection(json.dumps(payload["error"], ensure_ascii=False)))
                item = payload["data"][0]
                result = self._image(base64.b64decode(item["b64_json"], validate=True)) if item.get("b64_json") else None
                if item.get("url"):
                    # 10-19：4K 按 4K 计费，b64 却只有 1672x941；另下原图，取像素更多的。
                    full = await self._download(item["url"], limit)
                    if full and (result is None or full.width * full.height > result.width * result.height):
                        result = full
                if result is None:
                    raise DrawError("没有收到画好的图")
                return result
        except (TimeoutError, httpx.HTTPError):
            raise DrawError("这次没画出来") from None
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise DrawError("没有收到完整的图") from None

    @staticmethod
    def _image(data):
        mime, width, height = inspect_image(data, (*STILL, "GIF"))
        return ImageResult(data, mime, width, height)

    async def _download(self, url, limit):
        try:
            # 原图地址与 API 不一定同站，不能带上 API 的 Authorization。
            async with httpx.AsyncClient(timeout=limit, follow_redirects=True, trust_env=False) as client:
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE_BYTES:
                            return None
            return self._image(bytes(body))
        except (httpx.HTTPError, httpx.InvalidURL, DrawError):
            return None
