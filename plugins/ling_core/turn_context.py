"""Select the current conversation and compare candidate lines with private references."""
from __future__ import annotations

import re
import time
from difflib import SequenceMatcher

from . import output


_REACTION = re.compile(r"(?:哈+|h{2,}|笑死(?:我了)?|绷不住了?|乐了?|草|艹|哇[哦噢]?|爽了|绝了|泄洪了|[😂🤣👏👍😅])+[！!。～~]*", re.I)


def meme_post(m):
    if m.forward_text or m.forward_images or any(tag in m.text for tag in ("[文件]", "[视频]", "[语音", "[JSON 卡片")):
        return False
    return m.meme_image or (not m.spoken_text and bool(re.fullmatch(r"(?:\[表情(?::[^\]]+)?\]\s*)+", m.text)))


def asks_about_meme(m):
    words = (m.spoken_text or "").strip()
    return bool(re.search(r"[？?]|(?:吗|么|呢)[！!。]*$|为什么|怎么|是谁|什么|哪[个里]|求出处|帮.{0,5}(?:看|查|讲)|解释一下", words))


def directed_meme(m, history, names):
    if m.at_self or any((m.spoken_text or "").lstrip().startswith(n) for n in names if n):
        return True
    for old in reversed(history):
        if m.reply_to and old.is_self and m.reply_to in (old.msg_id, old.ref_idx):
            return True
        if (old.at_self and old.user_id == m.user_id and not (old.spoken_text or "").strip()
                and 0 <= m.time - old.time <= 5):
            return True
    return False


_TOPIC_IN_CAPTION = re.compile(
    r"机器人|机械臂|强化学习|机器学习|大模型|上下文窗口|提示词|幻觉率|神经网络|显存|GPU|CPU|"
    r"代码|编译器|数据库|递归|算法|物理|天文|量子|概率|统计学|考古|词源|"
    r"\b(?:bot|LLM|ChatGPT|DeepSeek)\b|AI\s*(?:推理|训练|智能体|助手)", re.I)


def can_offer_meme(m, history, names):
    if (":GroupMessage:" not in m.chat or not meme_post(m) or m.mentions or m.reply_to or m.is_self
            or asks_about_meme(m) or directed_meme(m, history, names)):
        return False
    if not (m.meme_interest or _TOPIC_IN_CAPTION.search(m.spoken_text or "")):
        return False
    return not any(old.meme_offer and old.msg_id != m.msg_id and old.images == m.images
                   and 0 <= m.time - old.time < 1800 for old in history)


def meme_reply_inputs(history, pending, names=()):
    """梗图保留在上下文，只有有话要说的来信才参与群聊调度。"""
    ids = {m.msg_id for m in pending if not m.is_self and not m.withdrawn}
    direct_at = {m.user_id: m.time for m in pending if m.at_self and not (m.spoken_text or "").strip()}
    self_ids = {x for m in history if m.is_self for x in (m.msg_id, m.ref_idx) if x}
    kept = []
    meme_time = None
    known = {m.msg_id for m in history}
    for m in [*history, *(m for m in pending if m.msg_id not in known)]:
        if m.withdrawn:
            continue
        if ":GroupMessage:" not in m.chat:
            if m.msg_id in ids:
                kept.append(m)
            continue
        words = (m.spoken_text if m.spoken_text is not None else m.text).strip()
        named = any(words.startswith(n) for n in names if n)
        directed = m.at_self or m.reply_to in self_ids or named or 0 <= m.time - direct_at.get(m.user_id, -1e20) <= 5
        if meme_time is not None and 0 <= m.time - meme_time <= 60 and m.mentions and not m.at_self and not named:
            continue  # 配着图点名另一位群友，不把这句当成叫翎插话。
        light = not words or _REACTION.fullmatch(words)
        if not m.is_self and not directed and not m.forward_text and not m.forward_images:
            if meme_post(m):
                meme_time = m.time
                if not m.mentions and (m.meme_offer or asks_about_meme(m)) and m.msg_id in ids:
                    kept.append(m)
                continue
            if meme_time is not None and 0 <= m.time - meme_time <= 60 and light and not m.images and words:
                continue
        meme_time = None
        if m.msg_id in ids:
            kept.append(m)
    return kept


def brief_meme_segments(indexed, new):
    """随口回梗图，最多选一个完整短句。实际问题、私聊及独立话题照常。"""
    brief = {m.msg_id for m in new if ":GroupMessage:" in m.chat and meme_post(m)
             and (m.meme_offer or not (m.spoken_text or "").strip() or _REACTION.fullmatch(m.spoken_text.strip()))
             and not asks_about_meme(m)}
    if not brief:
        return indexed
    # 单独问图时模型也可能引用图片本身。不要截短对这个问题的回答。
    for m in new:
        if m.msg_id not in brief and asks_about_meme(m):
            if m.reply_to:
                brief.discard(m.reply_to)
                brief -= {x.msg_id for x in new if x.ref_idx == m.reply_to}
            elif re.search(r"这[个张]?图|这[个张]?梗|图里|图中", m.spoken_text or ""):
                return indexed
    result, used = [], False
    for i, (target, lines) in indexed:
        if target not in brief and (target or len(brief) != len(new)):
            result.append((i, (target, lines)))
        elif not used and lines:
            kept, has_text, has_media = [], False, False
            for line in lines:
                if output.media(line):
                    if not has_media:
                        kept.append(line)
                        has_media = True
                elif not has_text and len(line) <= 24:
                    kept.append(line)
                    has_text = True
            if kept:
                result.append((i, (target, kept)))
                used = True
    return result


MIN_LINES = 150         # 11-08 管理员：只看 30 分钟时，60 轮里 35 轮不到 20 条，接不上前面的话题
LOOK_BACK = 12 * 3600


def select_context(msgs, new_from: float, now: float | None = None):
    now = time.time() if now is None else now
    cutoff = now - 30 * 60
    by_id = {m.msg_id: m for m in msgs}
    selected = {m.msg_id for m in msgs if m.time >= cutoff or m.time > new_from}
    selected |= {m.msg_id for m in msgs[-MIN_LINES:] if now - m.time <= LOOK_BACK}
    pending = list(selected)
    while pending:
        m = by_id[pending.pop()]
        for target in (m.reply_to, m.source_msg_id):
            if target in by_id and target not in selected:
                selected.add(target)
                pending.append(target)
    return [m for m in msgs if m.msg_id in selected]


def aliases(msgs) -> dict[str, str]:
    return {f"m{i}": m.msg_id for i, m in enumerate((m for m in msgs if not m.is_self), 1)}


def alias_ids(text: str, refs: dict[str, str], history) -> str:
    """把文字里出现的消息原始编号换成 m 别名，聊天记录里给她看的也是别名。
    工具写的叫醒原因里直接带着原始编号（「回复 #编号」）。NapCat 时代编号是短数字，她照着写也认得；
    官方通道的编号是一长串，同一条消息在原因和记录里成了两种写法，她把那串编号当正文发了出去，
    还把该发的图漏了（11-26）。编号在记录里但没有别名时补一个，补进的就是本轮用的那张别名表。"""
    reverse = {mid: alias for alias, mid in refs.items()}
    for mid in sorted({m.msg_id for m in history if not m.is_self and m.msg_id in text} - set(reverse)):
        refs[f"m{len(refs) + 1}"] = mid
        reverse[mid] = f"m{len(refs)}"
    return re.sub("|".join(map(re.escape, sorted(reverse, key=len, reverse=True))), lambda m: reverse[m[0]], text) if reverse else text


def _question(msg):
    text = msg.spoken_text if msg.spoken_text is not None else msg.text
    return re.search(r"[?？]|[吗么呢][。！!\s]*$", text) or any(
        word in text for word in ("再说一遍", "再讲一遍", "再回答", "再解释"))


def reply_targets(new, history):
    """新消息总可回应；群友引用旧问题回答别人时，不把旧问题再次当成提问。"""
    by_id = {m.msg_id: m for m in history}
    targets = {m.msg_id for m in new}
    for m in new:
        if not m.reply_to:
            continue
        old = by_id.get(m.reply_to)
        if old and m.mentions and not m.at_self and _question(old) and not _question(m):
            continue
        targets.add(m.reply_to)
    return targets


def _similar(a: str, b: str) -> bool:
    numbers = r"\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万]+(?=[年月天小时分秒次个条元块抽])"
    if re.findall(numbers, a) != re.findall(numbers, b):
        return False
    for marker in ("更正", "纠正", "更新", "改为"):
        if (marker in a) != (marker in b):
            return False
    for marker in ("不", "别", "没", "无", "未", "勿", "禁止"):
        for first, other in ((a, b), (b, a)):
            for match in re.finditer(re.escape(marker) + r"(.{3})", first):
                tail = match.group(1)
                if tail in other and marker + tail not in other:
                    return False
    a = re.sub(r"[^\w]", "", a.casefold())
    b = re.sub(r"[^\w]", "", b.casefold())
    if min(len(a), len(b)) < 12:
        return False
    match = SequenceMatcher(None, a, b, autojunk=False)
    blocks = match.get_matching_blocks()
    previous = 0
    for block in blocks:
        novel = a[previous:block.a]
        if len(novel) >= 10:
            reuse = SequenceMatcher(None, novel, b, autojunk=False).get_matching_blocks()
            if len(novel) - sum(x.size for x in reuse if x.size >= 4) >= 10:
                return False
        previous = block.a + block.size
    shared = [block.size for block in blocks if block.size >= 4]
    return match.ratio() >= .55 and (max(shared, default=0) >= 10 or len(shared) >= 2)


def _requested(new, target: str) -> bool:
    for m in new:
        text = m.spoken_text if m.spoken_text is not None else m.text
        question = "?" in text or "？" in text
        repeat = any(x in text for x in ("再说一遍", "再讲一遍", "再回答", "再解释"))
        if (m.msg_id == target and (question or repeat)) or ((m.at_self or ":FriendMessage:" in m.chat) and (question or repeat)):
            return True
    return False


def filter_repeats(indexed, new, sent: list[str], shadow: list[str]):
    """Return indexed segments and rejected lines, retaining segment indices for mentions."""
    kept, rejected = [], []
    for index, (target, lines) in indexed:
        remaining = []
        for line in lines:
            source = "" if line.startswith("[图 ") else next((kind for kind, refs in (("sent", sent), ("shadow", shadow))
                           if any(_similar(line, old) for old in refs)), "")
            if source and not _requested(new, target):
                rejected.append({"segment": index, "text": line, "reason": "repeat_" + source})
            else:
                remaining.append(line)
        if remaining:
            kept.append((index, (target, remaining)))
    return kept, rejected
