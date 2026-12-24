"""长回复一条条发会刷屏（11-08 第 1743 轮连发 11 条，群友骂了）。一段超过 5 行或 300 字时，发成“第一句、图片、结尾句”，开头结尾一般是招呼和收尾，和正文无关，中间画成一张图，链接另外发文字。"""
import hashlib
import re
import time
from functools import lru_cache
from pathlib import Path

import astrbot.api.message_components as Comp
from PIL import Image, ImageDraw, ImageFont

from . import output

MAX_LINES, MAX_CHARS = 5, 300
OFFICIAL_SPLIT_MAX_LINES = 2
OFFICIAL_SPLIT_MAX_CHARS = 80
OFFICIAL_MAX_CHARS = 4500     # 官方单条消息上限约 5000 字，超过就退回转图片（A4 兜底）
EDGE_CHARS = 60
FONT = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
SANS, MONO = 2, 7      # 这个字体文件里简体无衬线和等宽的序号
WIDTH, PAD = 1000, 56
TEXT, CODE = 38, 31
GAP = 18
INK, BACK, CODE_BACK = "#202124", "#FFFFFF", "#F1F3F4"
_URL = re.compile(r"https?://[^\s<>，。；！？、）」”\"')]+")
_FENCE = re.compile(r"^(?:`{3,}|~{3,})")
_STRUCTURED_LINE = re.compile(r"^(?:#{1,6}\s+|[-*•·]\s+|\d{1,2}[.、)）]\s+)")
_END = re.compile(r".+?[。！？!?]")
_NO_GLYPH = re.compile("[\U00010000-\U0010FFFF️‍]")   # 字体里没有表情，画出来是方块
_WORD = re.compile(r"[A-Za-z0-9_\-./:%+=&?#@]+|.")
_ready: dict[str, tuple[Path, str]] = {}


@lru_cache
def _font(size, index):
    return ImageFont.truetype(FONT, size, index=index)


def _wrap(text, font, width):
    rows, row = [], ""
    for word in _WORD.findall(text):
        if font.getlength(row + word) <= width or word in "，。、；：！？）」』”’,.;:!?)":   # 标点宁可出格也不放行首
            row += word
        elif font.getlength(word) <= width:
            rows.append(row)
            row = word
        else:
            for char in word:
                if font.getlength(row + char) > width:
                    rows.append(row)
                    row = ""
                row += char
    return [*rows, row]


def _blocks(lines):
    """按代码块切开：(是否代码, 行)。模型爱写的 Markdown 粗体和标题号去掉。"""
    code = False
    for line in lines:
        if _FENCE.match(line):
            code = not code
        elif code:
            yield True, line
        else:
            yield False, re.sub(r"^#{1,6}\s+", "", line.replace("**", ""))


def render(lines, path):
    rows = []                      # (字体, 行高, 文字, 是否代码, 段前)
    previous = None
    for code, line in _blocks(lines):
        font = _font(CODE if code else TEXT, MONO if code else SANS)
        height = round((CODE if code else TEXT) * (1.45 if code else 1.6))
        width = WIDTH - 2 * PAD - (48 if code else 0)
        for i, row in enumerate(_wrap(_NO_GLYPH.sub("", line).strip() or " ", font, width)):
            rows.append((font, height, row, code, GAP if not i and previous is not None and not (code and previous) else 0))
        previous = code
    total = 2 * PAD + sum(height + before for _, height, _, _, before in rows)
    image = Image.new("RGB", (WIDTH, total), BACK)
    draw = ImageDraw.Draw(image)
    y = PAD
    for font, height, row, code, before in rows:
        y += before
        if code:
            draw.rectangle((PAD, y, WIDTH - PAD, y + height), fill=CODE_BACK)
        draw.text((PAD + (24 if code else 0), y + height / 2), row, font=font, fill=INK, anchor="lm")
        y += height
    image.save(path, "PNG", optimize=True)


def _split_head(texts):
    """第一句留作文字。第一行太长就只取到第一个句号，剩下的进图。开头就是代码块的不留。"""
    if _FENCE.match(texts[0]):
        return "", texts
    first, match = texts[0], _END.match(texts[0])
    if len(first) > EDGE_CHARS and match and len(match[0]) < len(first):
        return match[0], [first[len(match[0]):], *texts[1:]]
    return first, texts[1:]


def _split_tail(rest):
    """最后一行够短、不在代码块里，就留作结尾句。太长的是正文，留在图里。"""
    if len(rest) < 2 or len(rest[-1]) > EDGE_CHARS or _FENCE.match(rest[-1]) or list(_blocks(rest))[-1][0]:
        return rest, ""
    return rest[:-1], rest[-1]


def _is_structured(texts):
    return any("**" in line or _FENCE.match(line) or _STRUCTURED_LINE.match(line) for line in texts)


def fold(segments, folder, official: bool = False):
    """segments 的写法同 output.parse。太长的段换成 第一句、[图 long:编号]、链接、原有的媒体行、结尾句。
    官方渠道文字容量大（markdown 单条约 5000 字），仅极简短的日常两句内（<=2 行且 <=80 字且无加粗/列表/代码块）拆条发，
    其余多行、较长或结构化回复统一合并成一条消息发出（A4，超过 OFFICIAL_MAX_CHARS 再转图），减少刷屏并省被动回复额度。"""
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.png"):
        if old.stat().st_mtime < time.time() - 86400:
            old.unlink()
    result = []
    for reply_to, lines in segments:
        media = [line for line in lines if output.media(line)]
        texts = [line for line in lines if not output.media(line)]
        total_chars = sum(map(len, texts))
        if official:
            if len(texts) <= 1 and total_chars <= OFFICIAL_MAX_CHARS:
                result.append((reply_to, lines))
                continue
            if (len(texts) <= OFFICIAL_SPLIT_MAX_LINES
                    and total_chars <= OFFICIAL_SPLIT_MAX_CHARS
                    and not _is_structured(texts)):
                result.append((reply_to, lines))
                continue
            if total_chars <= OFFICIAL_MAX_CHARS:
                result.append((reply_to, ["\n".join(texts), *media]))
                continue
        elif len(texts) <= MAX_LINES and total_chars <= MAX_CHARS:
            result.append((reply_to, lines))
            continue
        head, rest = _split_head(texts)
        rest, tail = _split_tail(rest)
        whole = "\n".join(rest)
        ident = hashlib.sha1(whole.encode()).hexdigest()[:16]
        render(rest, folder / f"{ident}.png")
        _ready[ident] = (folder / f"{ident}.png", whole)
        prose = "\n".join(line for code, line in _blocks(rest) if not code)    # 代码里的地址不是给人点的
        links = list(dict.fromkeys(_URL.findall(prose)))[:3]
        result.append((reply_to, [*([head] if head else []), f"[图 long:{ident}]", *links, *media, *([tail] if tail else [])]))
    return result


async def resolve(chat, ident):
    """聊天记录里存全文，翎之后还看得到自己说过什么。"""
    ready = _ready.pop(ident, None)
    return ready and (Comp.Image.fromFileSystem(str(ready[0])), ready[1])
