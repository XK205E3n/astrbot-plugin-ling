"""什么时候叫醒翎。只决定时机，说不说由她自己在这一轮里定。

沿用旧 MaiBot 调过的行为：
- 被 @、引用她、叫她名字、私聊：马上叫醒。
- 其余按发言频率攒消息：talk_value=0.2 时攒 5 条；不够时，群里安静的时间按平均发言间隔折算成消息数，
  但至少要有一条真消息（纯沉默不叫醒）。
- 刚和她说过话的人接着说（15 分钟内），或者她刚说完话 3 分钟内有人说话：从那条消息算起最多等一分钟。
- 「对话中」的人不 @ 也接得快：等 8 秒看还有没有下一句，从第一条算起最多 12 秒（管理员 11-07 定；原来要等满一分钟）。
  谁算对话中不按固定时长：15 分钟内找过她或她回过的人再说话，先判断这句是不是还在跟她说（main 里调模型），
  是才走快路；判过一次「不是」就算退出，直到这人再来找她。引用或 @ 别人的直接算不是。
"""
from __future__ import annotations

import time

from .transcript import Msg
from .turn_context import meme_reply_inputs

PARTNER_WINDOW = 15 * 60
AFTER_SPEAK_WINDOW = 3 * 60
PARTNER_MAX_WAIT = 60.0
CONVERSATION_SETTLE = 8.0      # 11-07：管理员回她「按红色按钮的」等满 60 秒；管理员把推荐的 3 秒改成 8 秒，好接住分两条发的话
CONVERSATION_MAX_WAIT = 12.0
AT_WAIT = 5.0
INTERVAL_WINDOW = 30 * 60
MIN_AVG_INTERVAL = 5.0


def wake_delay(msgs: list[Msg], pending: list[Msg], *, talk_value: float, names: list[str],
               now: float | None = None) -> float | None:
    """返回还要等几秒再叫醒（0 = 现在），None = 暂时不叫醒、等下一条消息。"""
    now = time.time() if now is None else now
    others = meme_reply_inputs(msgs, pending, names)
    if not others:
        return None
    bare = next((m for m in others if m.at_self and _bare_at(m)), None)
    if bare:
        if any(m.user_id == bare.user_id and m.time > bare.time and not _bare_at(m) for m in others):
            return 0.0
        if any((m.at_self and not _bare_at(m)) or _quotes_self(msgs, m)
               or any(m.text.lstrip().startswith(n) for n in names) for m in others):
            return 0.0
        return max(0.0, AT_WAIT - (now - bare.time))
    if any(m.at_self or _quotes_self(msgs, m) or any(m.text.lstrip().startswith(n) for n in names) for m in others):
        return 0.0

    threshold = max(1, round(1 / talk_value)) if talk_value > 0 else 10**9
    if len(others) >= threshold:
        return 0.0
    waits = [max(0, m.time + AT_WAIT - now) for m in others if m.meme_offer and talk_value > 0]
    avg = _avg_interval(meme_reply_inputs(msgs, msgs, names), now)
    if avg:
        last = max(m.time for m in others)
        waits.append(max(0.0, (threshold - len(others)) * avg - (now - last)))
    for wait in (_conversation_wait(msgs, others, names, now), _partner_wait(msgs, others, now)):
        if wait is not None:
            waits.append(wait)
    return min(waits) if waits else None


def _addresses(msgs: list[Msg], m: Msg, names: list[str]) -> bool:
    return m.at_self or _quotes_self(msgs, m) or any(m.text.lstrip().startswith(n) for n in names)


def _touched(msgs: list[Msg], names: list[str]) -> dict[str, float]:
    """人 -> 最近一次和翎来回（找她，或她回他）的时间。"""
    by_id = {m.msg_id: m for m in msgs}
    touched = {}
    for m in msgs:
        target = by_id.get(m.source_msg_id or m.reply_to) if m.is_self else None
        if target:
            touched[target.user_id] = max(touched.get(target.user_id, 0), m.time)
        elif not m.is_self and _addresses(msgs, m, names):
            touched[m.user_id] = max(touched.get(m.user_id, 0), m.time)
    return touched


def interjecting(msgs: list[Msg], new: list[Msg], names: list[str]) -> bool:
    """这一轮没人 @ 她、引用她、提到她，也没有判定还在跟她说的人。"""
    return bool(new) and not any(m.to_ling or _addresses(msgs, m, names) or any(n in m.text for n in names) for m in new)


def followup_candidate(msgs: list[Msg], m: Msg, names: list[str]) -> bool:
    """这条要不要判断「是不是还在跟翎说」。"""
    if m.is_self or m.to_ling is not None or _addresses(msgs, m, names):
        return False
    target = next((x for x in msgs if x.msg_id == m.reply_to), None)
    if m.mentions or (target and not target.is_self):      # 在找别人
        return False
    since = _touched(msgs, names).get(m.user_id)
    if since is None or not 0 <= m.time - since <= PARTNER_WINDOW:
        return False
    # 判过一次「不是」就算退出了对话，直到这人再来找她。
    return not any(x.user_id == m.user_id and x.to_ling is False and x.time > since for x in msgs)


def _conversation_wait(msgs: list[Msg], others: list[Msg], names: list[str], now: float) -> float | None:
    touched = _touched(msgs, names)
    talking = [m for m in others if m.to_ling and 0 <= m.time - touched.get(m.user_id, -1e18) <= PARTNER_WINDOW]
    if not talking:
        return None
    first, last = min(m.time for m in talking), max(m.time for m in talking)
    return max(0.0, min(last + CONVERSATION_SETTLE, first + CONVERSATION_MAX_WAIT) - now)


def _bare_at(m: Msg) -> bool:
    body = m.spoken_text if m.spoken_text is not None else m.text.removeprefix("@翎")
    return (not body.strip() and m.text.strip() == "@翎"
            and not (m.images or m.forward_images or m.forward_text))


def _quotes_self(msgs: list[Msg], m: Msg) -> bool:
    if not m.reply_to:
        return False
    target = next((x for x in reversed(msgs) if m.reply_to in (x.msg_id, x.ref_idx)), None)
    return bool(target and target.is_self)


def _avg_interval(msgs: list[Msg], now: float) -> float | None:
    times = [m.time for m in msgs if not m.is_self and now - m.time <= INTERVAL_WINDOW]
    if len(times) < 2:
        return None
    return max(MIN_AVG_INTERVAL, (times[-1] - times[0]) / (len(times) - 1))


def _partner_wait(msgs: list[Msg], others: list[Msg], now: float) -> float | None:
    mine = [m for m in msgs if m.is_self]
    if not mine:
        return None
    last_spoke = mine[-1].time
    replied_to = {}                         # 她回过的人 -> 最近一次回他的时间
    by_id = {m.msg_id: m for m in msgs}
    for m in mine:
        # 不显示引用的回复只记在 source_msg_id；11-07 前只认 reply_to，这样的人常被当成路人等好几分钟。
        target = by_id.get(m.source_msg_id or m.reply_to)
        if target:
            replied_to[target.user_id] = m.time
    arrivals = [m.time for m in others
                if 0 <= m.time - replied_to.get(m.user_id, -1e18) <= PARTNER_WINDOW
                or 0 <= m.time - last_spoke <= AFTER_SPEAK_WINDOW]
    if not arrivals:
        return None
    return max(0.0, PARTNER_MAX_WAIT - (now - min(arrivals)))
