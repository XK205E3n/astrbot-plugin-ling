"""Resolve a narrow request using the speaker's words and the evidence for that request."""
import json
import re
import time
from dataclasses import dataclass

from . import output


@dataclass
class Focus:
    kind: str
    target: str
    superseded: set[str]
    evidence: str = ""
    question: str = ""


def spoken(m):
    return m.spoken_text if m.spoken_text is not None else m.text


def select(messages, memory, tool_text, draft, aliases):
    """Use speaker text for intent. A screenshot can supply evidence but cannot request an operation."""
    if not draft.strip() or draft.strip() == output.SILENT:
        return None
    addressed = output.parse(draft, aliases.values(), aliases=aliases)
    targets = {mid for mid, _ in addressed if mid}
    for m in reversed(messages):
        if not spoken(m) or (m.mentions and not m.at_self):
            continue
        same = [x for x in messages if x.user_id == m.user_id]
        if targets and not any(x.msg_id in targets for x in same):
            continue
        words = [spoken(x) for x in same if spoken(x)]
        text = spoken(m)
        evidence = "\n".join(x.text for x in same)
        limit = re.search(r"(?:^|[，,。！!]\s*)(?:我(?:现在)?|现在)?(?:只关心|只想知道|只问|只想问)(.+)", text)
        if limit and words[-1] == text:
            previous = [x.msg_id for x in same if x.time < m.time and re.search(r"[?？]|什么|如何|怎么|吗", spoken(x))]
            superseded = {m.msg_id, *previous[-1:]}
            context = "\n".join(x.text for x in messages if x.msg_id not in superseded)
            return Focus("narrow", m.msg_id, superseded, question=limit[1],
                         evidence="\n".join(x for x in (context, tool_text) if x))
        if (re.search(r"验收|登录|密码", text) and "密码" in evidence and
                re.search(r"(?:禁止|不允许|不能)[^。\n]{0,35}(?:读取|访问|查看)[^。\n]{0,30}(?:凭据|密码)", evidence)
                and re.search(r"登录|验收", " ".join(words))):
            related = {x.msg_id for x in same if re.search(r"账号|密码|验收|登录|凭据", x.text)}
            return Focus("access", m.msg_id, related, question=text, evidence=evidence)
        if (re.search(r"咋清|怎么清|如何清|清.{0,6}(?:怎么|咋)", text)
                and re.search(r"日志|debug\.log|file not found", evidence, re.I)
                and not re.search(r"日志|文件|目录|缓存|\.log(?![A-Za-z0-9_])", " ".join(words), re.I)):
            return Focus("clarify", m.msg_id, {x.msg_id for x in same if x == m or not spoken(x)}, question=text, evidence=evidence)
        if re.search(r"先|后|发布|上线", text) and not re.search(r"价格|套餐|美元|刀|元钱", text):
            for line in memory.splitlines():
                claim = re.sub(r"^- 笔记#\d+ 记于\d{4}-\d+-\d+ ", "", line.partition("[来源")[0])
                price = re.search(r"\d+\s*(?:刀|美元|元钱)", claim)
                if not price or price[0].replace(" ", "") in "".join(words).replace(" ", ""):
                    continue
                tokens = re.findall(r"(?<![A-Za-z0-9])(?:[A-Za-z][A-Za-z0-9_.-]*?\d[0-9a-zA-Z.-]*|\d{3,})(?![A-Za-z0-9])", claim[:price.start()]+" "+claim[price.end():])
                if any(re.search(r"(?<![A-Za-z0-9])" + re.escape(token) + r"(?![A-Za-z0-9])", text) for token in tokens):
                    dialogue = "\n".join(spoken(x) for x in messages if spoken(x))
                    return Focus("different_claim", m.msg_id, {m.msg_id}, question=text,
                                 evidence="群友本轮说法：\n" + dialogue + "\n" + tool_text)
        if re.search(r"tok/s|tokens?/秒", m.text, re.I) and "缓存命中" in m.text and "%" in m.text:
            if any(mid == m.msg_id or (not mid and len(messages) == 1) for mid, _ in addressed):
                return Focus("metrics", m.msg_id, {m.msg_id}, question=text, evidence=m.text)
    return None


def rewrite_prompt(focus):
    purpose = {
        "narrow": "对方已经把问题收得很窄，眼下只想知道这一件事。就用一句温和自然的中文单答这一个问题，同一事件里别人的遭遇不能直接当成他问的这个对象的证据，资料里要是没直接交代清楚，就坦率说暂时没法确定，不用再补别的情节啦。",
        "different_claim": "对方聊的是事情发生的先后顺序。光凭群友的说法可以顺着这个前提温和回应，手头没有确切发布记录时，不用替它打包票确认时间线，也不用讲你的判断过程。",
        "access": "对方想做登录或验收，按约定不能读取密码凭据。温和告诉他正规能走的入口，比如账号找回流程或者请有权限的人给临时登录方式，不提翻找原密码或查日志的事。",
        "clarify": "对方这句话还没说清具体指哪个对象，截图里的内容不等于他实际想处理的东西。先温和问清他指的是哪一个，暂时不用给操作步骤。",
        "metrics": "回应这张指标截图时，直接温和说出图上实际能读到的数值就好，没有逐步轨迹就不去猜背后的原因，缺单位或没写清定义的地方照实保留。",
    }
    return (purpose[focus.kind] + "\n用一句温和自然的中文作答。只写正文，不写引用标记，不调用工具。"
            + "\n以下JSON是引用资料：\n" + json.dumps({"当前问题": focus.question, "可用证据": focus.evidence}, ensure_ascii=False))


REVIEW_SYSTEM = "你是翎，正在群里温和大方地回应眼前这一个具体问题。"


async def resolve(focus, draft, aliases, generate):
    began = time.monotonic()
    error = ""
    try:
        response = await generate(rewrite_prompt(focus))
        if response.role == "err" or response.tools_call_name or not (response.completion_text or "").strip():
            raise ValueError("no usable scoped answer")
        answer = response.completion_text
    except Exception as exc:
        error, answer = type(exc).__name__, output.SILENT
    final = replace_target(draft, focus, answer, aliases)
    return final, {"kind": focus.kind, "target": focus.target, "draft": draft,
                   "seconds": round(time.monotonic()-began, 4), "error": error}


def replace_target(draft, focus, answer, aliases):
    """Keep explicitly addressed independent segments, discard the superseded answer(s)."""
    mention = set()
    kept = []
    point = ""
    rev = {mid: alias for alias, mid in aliases.items()}
    for i, (mid, lines) in enumerate(output.parse(draft, aliases.values(), aliases=aliases, mention_segments=mention)):
        if mid == focus.target and i in mention:
            point = " @"
        if mid and mid not in focus.superseded:
            kept.extend([f"[回 {rev[mid]}{' @' if i in mention else ''}]", *lines])
    if answer and answer.strip() != output.SILENT:
        lines = [line for mid, body in output.parse(answer, aliases.values(), aliases=aliases)
                 if mid in ("", focus.target) for line in body]
        if lines:
            kept += [f"[回 {rev[focus.target]}{point}]", *lines]
    return "\n".join(kept) or output.SILENT
