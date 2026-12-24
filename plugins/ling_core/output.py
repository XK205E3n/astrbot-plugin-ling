"""把模型写的结果拆成要发的消息。"""
from __future__ import annotations

import re
from collections.abc import Collection

# 官方通道的消息编号形如 ROBOT1.0_kV7H…，是一长串字母、数字和 . _ - !；NapCat 时代是短数字。
# 下面几种编号规则原来只认数字和 m 别名，官方编号认不出来：工具叫醒原因里的「回复 #编号」被她照抄，
# 当成正文发进了群（11-26）。现在认得，而且正文里出现这种编号一律删掉，内部编号不外发。
_OFFICIAL_ID = r"ROBOT[0-9]+(?:\.[0-9]+)*_[A-Za-z0-9._!-]+"
_ID = rf"(?:[0-9]+|m[0-9]+|{_OFFICIAL_ID})"      # 带「回」字的引用标记里可以写的编号
_TAG_ID = rf"(?:m[0-9]+|{_OFFICIAL_ID})"         # 不带「回」字的简写。纯数字不算：正文里的 [123] 不是标记
_REPLY = re.compile(rf"^\[回\s*#?({_ID})(?:\s+(@))?\s*\]\s*")
# 错误协议只认控制词，不把普通的「[回 老家]」等正文当成标记。
_REPLY_MARKER = re.compile(
    r"^\[(?:[A-Z]\s+)?回\s*(?:(?:消息(?:编号)?|群友消息)\s*)?"
    rf"(?:#?{_ID}(?:\s*[/、,，]\s*#?{_ID})*(?:\s*@[^\]\r\n]+)?|群友(?=\s*@))?\s*@?\s*\]\s*"
)
_MEDIA = re.compile(r"^\[图\s+(\w+):(\S+?)\]$")
_SHORT_MARKER = re.compile(rf"^\[({_TAG_ID})\](?!\()\s*")
_INLINE_REF = re.compile(r"(?:(?<=[\u3400-\u9fff]) +|(?<![\w/`]))#?(m[0-9]+)\s+(?=那位|这位|那条|这条)")
_MEDIA_MARKER = re.compile(r"^\[图(?:\s+[^\]\r\n]*|已生成)?\]\s*")
SILENT = "[不说]"
# 代码、链接、引文和媒体编号里的标点属于原文。
_PROSE_TOKEN = re.compile(r"""(`+).*?\1|https?://[^\s<>，。；！？]+|“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|"[^"]*"|'[^']*'|\]\([^\s)]*\)|\[图\s+[^\]]+\]|[;；]+""")


# 破折号是 AI 味最重的标记之一（11-05 查过）。正文里换成逗号，引文、代码和链接不动。
_DASH = re.compile(_PROSE_TOKEN.pattern + r"|(?P<dash>[，,]?—{2,}[，,]?)")


def _no_dash(token):
    if not token["dash"]:
        return token[0]
    return "" if token.string[:token.start()].endswith(tuple("。！？…：）!?:")) else "，"


def chat_lines(text: str):
    fence = ""
    for raw in (text or "").splitlines():
        line = raw.strip()
        marker = re.match(r"^(?:`{3,}|~{3,})", line)
        if fence or marker:
            yield line
            if fence and line == fence:
                fence = ""
            elif not fence:
                fence = marker[0]
            continue
        line = _DASH.sub(_no_dash, line).strip("，")
        offset = 0
        for token in _PROSE_TOKEN.finditer(line):
            if token[0][0] in ";；":
                if part := line[offset:token.start()].strip():
                    yield part
                offset = token.end()
        if part := line[offset:].strip():
            yield part


# 有的模型把引用指令写成 BBCode、HTML 或 Markdown 强调。只识别编号，不解释普通方括号。
_CONTROL_BODY = rf"(?:回\s*(?:(?:消息(?:编号)?|群友消息|编号)\s*)?#?{_ID}(?:\s*[/、,，]\s*#?{_ID})*(?:\s*@[^][<>\r\n]*)?|#?{_TAG_ID})"
_WRAPPED = re.compile(r"(?:(?:\[/?(?:i|b|u)\]|</?(?:i|b|em|strong)>|\*\*|__)\s*)+"
                      r"\[?\s*(" + _CONTROL_BODY + r")\s*\]?"
                      r"(?:\s*(?:\[/(?:i|b|u)\]|</?(?:i|b|em|strong)>|\*\*|__))+", re.I)
# 正文里的官方消息编号不分位置一律删掉（最后一项区分大小写，别的「robot1_…」之类不动）。
_EMBEDDED = re.compile(r"(?<!\w)\[" + _CONTROL_BODY + r"\](?!\()|(?a:(?<![\w/])#m[0-9]+(?![\w/]))|(?-i:" + _OFFICIAL_ID + ")", re.I)


def strip_controls(body):
    return _EMBEDDED.sub("", _WRAPPED.sub("", body))


_BARE_LINE = re.compile(rf"^#({_TAG_ID})$")


def parse(text: str, known_ids: Collection[str] = (), *,
          mention_segments: set[int] | None = None, aliases: dict[str, str] | None = None) -> list[tuple[str, list[str]]]:
    """拆成几段 (要引用的消息编号, 这段每行一条的消息)。一轮可以分别回几个人（P4 里四个模型都这么写）。
    不说话时返回空列表；mention_segments 收集请求点名的非空段下标。"""
    segments = [("", [])]
    requested = set()
    fence = ""
    for line in chat_lines(text):
        delimiter = re.match(r"^(?:`{3,}|~{3,})", line)
        if fence or delimiter:
            if line:
                segments[-1][1].append(line)
            if fence and line == fence:
                fence = ""
            elif not fence:
                fence = delimiter[0]
            continue
        if wrapped := _WRAPPED.match(line):
            body = wrapped[1].removeprefix("#")
            line = "[" + body + "]" + line[wrapped.end():]
        if bare := _BARE_LINE.fullmatch(line):
            line = "[" + bare[1] + "]"
        if marker := _REPLY_MARKER.match(line) or _SHORT_MARKER.match(line):
            m = _REPLY.match(line)
            ref = marker.group(1) if marker.re is _SHORT_MARKER else (m.group(1) if m else "")
            target = (aliases or {}).get(ref, ref)
            target = target if target in known_ids else ""
            segments.append((target, []))
            if target and m and m.group(2):
                requested.add(len(segments) - 1)
            line = line[marker.end():]
        while marker := _MEDIA_MARKER.match(line):        # 只拆行首协议；错误标记不能吞掉后面的正文。
            tag = marker.group().strip()
            if media(tag):
                segments[-1][1].append(tag)
            line = line[marker.end():]
        if line and line != SILENT:
            if aliases and "`" not in line:
                line = _INLINE_REF.sub(lambda m: "" if m[1] in aliases else m[0], line)
            clean = []
            offset = 0
            for token in _PROSE_TOKEN.finditer(line):
                clean.extend((strip_controls(line[offset:token.start()]), token[0]))
                offset = token.end()
            line = "".join(clean) + strip_controls(line[offset:])
            if line.strip():
                segments[-1][1].append(line.strip())
    kept = [(i, s) for i, s in enumerate(segments) if s[1]]
    if mention_segments is not None:
        mention_segments.update(j for j, (i, _) in enumerate(kept) if i in requested)
    return [s for _, s in kept]


def media(line: str) -> tuple[str, str] | None:
    """`[图 draw:abc]` → ("draw", "abc")；不是媒体行返回 None。"""
    m = _MEDIA.match(line)
    return (m.group(1), m.group(2)) if m else None


def no_final_period(segments):
    """每行末尾的句号去掉（管理员 11-08 定：她 77.5% 的句子带句号，群友 0.6%）。代码块不动，转成图的长内容已经在图里了。"""
    result = []
    for reply_to, lines in segments:
        kept, fence = [], ""
        for line in lines:
            delimiter = re.match(r"^(?:`{3,}|~{3,})", line)
            if fence or delimiter:
                kept.append(line)
                if fence and line == fence:
                    fence = ""
                elif not fence:
                    fence = delimiter[0]
                continue
            kept.append(line.removesuffix("。") or line)
        result.append((reply_to, kept))
    return result


QUOTE_AFTER = 5     # 回应的那条之后别人又说了这么多条，就带上引用，不然大家不知道她在接哪句


def needs_quote(msgs, reply_to: str) -> bool:
    """她回应的消息已经被后面的话盖过去了，发出去时要显示引用。"""
    if not reply_to:
        return False
    pos = next((i for i, m in enumerate(msgs) if reply_to in (m.msg_id, m.ref_idx)), None)
    if pos is None:
        return True                     # 太早的消息不在记录里，更要引用
    return sum(not m.is_self for m in msgs[pos + 1:]) >= QUOTE_AFTER
