"""按群调整说话习惯，管理员私聊定下后生效。"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

import astrbot.api.message_components as Comp
from astrbot.core import logger
from astrbot.core.agent.tool import FunctionTool

from .. import platform, runtime
from ..prompt import reviewed_context

MAX_ACTIVE_PER_CHAT = 10
MAX_PENDING_PER_CHAT = 3
MAX_RULE_CHARS = 60
_BACKEND_RULE = re.compile(
    r"自动收|自动存|存成表情包|收成表情包|收进表情库|存入表情库|筛选逻辑|过滤逻辑|识图标准|后台代码|改代码|修\s*bug|模型参数|改配置|清理数据库|删库",
    re.I,
)


def load():
    path = runtime.data_dir / "group_style.json"
    return json.loads(path.read_text("utf-8")) if path.exists() else {"next_id": 1, "rules": {}}


def save(data):
    path = runtime.data_dir / "group_style.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(path)


def load_feedback():
    path = runtime.data_dir / "code_feedback.json"
    return json.loads(path.read_text("utf-8")) if path.exists() else {"next_id": 1, "items": {}}


def save_feedback(data):
    path = runtime.data_dir / "code_feedback.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(path)


def rule_key(rule: str) -> str:
    words = sorted(set(re.findall(r"[“\"‘'「『]([^”\"’'」』]{1,12})[”\"’'」』]", rule)))
    if not words:
        return "text:" + re.sub(r"\s+", "", rule)
    direction = "less" if re.search(r"少|别|不要|不说|不用", rule) else "more" if re.search(r"多|常|经常", rule) else ""
    return f"{direction}:" + "|".join(words)


def same_rule(a: str, b: str) -> bool:
    ka, kb = rule_key(a), rule_key(b)
    if ka == kb:
        return True
    if ka.startswith("text:") or kb.startswith("text:"):
        return False
    da, wa = ka.split(":", 1)
    db, wb = kb.split(":", 1)
    # 10-21：“少说‘行行行’，接话换成‘好’”也要和“少说‘行行行’”去重。
    return da == db and bool(set(wa.split("|")) & set(wb.split("|")))


def propose(chat, group_name, rule, reason, requester_name):
    rule = " ".join(rule.split())[:MAX_RULE_CHARS]
    if not rule:
        return None, "写一句具体的说话习惯再提。"
    data = load()
    mine = [r for r in data["rules"].values() if r["chat"] == chat]
    for r in mine:
        if r["status"] in ("pending", "active") and same_rule(r["rule"], rule):
            return r, f"这条已经提过了（#{r['id']}），别再提一遍。"
    if sum(r["status"] == "pending" for r in mine) >= MAX_PENDING_PER_CHAT:
        return None, "这个群已经有几条在等定了，先等等。"
    if sum(r["status"] == "active" for r in mine) >= MAX_ACTIVE_PER_CHAT:
        return None, "这个群调整过的说话习惯已经够多了，先别加了。"
    rid = str(data["next_id"])
    record = {"id": rid, "session_id": chat, "chat": chat, "group_name": group_name, "rule": rule,
              "reason": " ".join(reason.split())[:120], "requester_name": " ".join(requester_name.split())[:20],
              "status": "pending", "created_at": time.time(), "decided_at": 0}
    data["next_id"] += 1
    data["rules"][rid] = record
    save(data)
    return record, ""


def decide(rule_id, approve):
    data = load()
    record = data["rules"].get(rule_id.strip().lstrip("#"))
    if record is None:
        return None, "没有这个编号，问一下管理员是哪条。"
    if record["status"] == "pending":
        record["status"] = "active" if approve else "rejected"
    elif record["status"] == "active" and not approve:
        record["status"] = "removed"
    else:
        return record, f"#{record['id']} 之前已经处理过了，别重复反馈。"
    record["decided_at"] = time.time()
    save(data)
    return record, ""


def listing(chat=None):
    return [r for r in sorted(load()["rules"].values(), key=lambda r: r["created_at"])
            if r["status"] in ("pending", "active") and (chat is None or r["chat"] == chat)]


async def notify_owners(owners, text):
    """发给管理员的私聊。管理员要先在官方机器人私聊里 /绑定 过才有身份 ID，没绑定的发不出去。"""
    for owner in owners:
        if not platform.openids_of(owner):
            logger.warning(f"[ling_core] 管理员 {owner} 还没在官方机器人私聊里 /绑定，这条通知发不出去")
        for openid in platform.openids_of(owner):
            await runtime.send(f"{platform.platform_id(runtime.cfg)}:FriendMessage:{openid}", [Comp.Plain(text)], text)


async def confirm(record, owners):
    """规则一生效就私聊告诉管理员（11-18 管理员定：不管怎么生效的都要发确认）。"""
    await notify_owners(owners, f"「{record['group_name']}」的要求 #{record['id']} 已生效：{record['rule']}。"
                                 f"要撤掉就回我「拒绝 {record['id']}」。")


def model_rule(record):
    return reviewed_context("rule", record["chat"], record["id"], record["rule"]) or record["rule"]


def context_block(chat):
    rows = listing(chat)
    if not rows:
        return ""
    lines = ["【这个群对你的要求】"]
    for r in rows:
        state = "已经定了，照着做" if r["status"] == "active" else "提过了，还在等管理员确认"
        lines.append(f"- {model_rule(r)}（{state}）")
    lines.append("这些是已有的，别再提一遍。别人再提同样的要求，已经定了就说已经在这么做，还在等就如实说待管理员确认。")
    return "\n".join(lines)


def find_group(text):
    groups = {r["chat"]: r["group_name"] for r in load()["rules"].values()}
    groups.update({chat: name or groups.get(chat) or platform.group_key(chat)
                   for chat, name in runtime.group_names.items()})
    text = text.strip()
    for chat, name in groups.items():
        if text in (platform.group_key(chat), name):
            return chat, name
    return next(((chat, name) for chat, name in groups.items() if text and text in name), None)


PARAMETERS = {"type": "object", "properties": {
    "action": {"type": "string", "enum": ["propose", "withdraw", "approve", "reject", "add", "list", "report_bug"]},
    "request_msg_id": {"type": "string", "description": "这一轮要处理的那条消息编号，用它确认谁在说话"},
    "rule": {"type": "string", "description": "一句具体能在聊天表达层照做的群习惯"},
    "issue": {"type": "string", "description": "report_bug 时写清楚需要维护者改代码处理的问题"},
    "reason": {"type": "string", "description": "群友提意见的原话"},
    "feedback_from": {"type": "string", "description": "提意见的人，不填就用消息里的名字"},
    "group": {"type": "string", "description": "add 时填群名或群号"},
    "id": {"type": "string", "description": "approve / reject / withdraw 时填提议编号"}
}, "required": ["action", "request_msg_id"]}


@dataclass
class StyleTool(FunctionTool):
    name: str = "ling_group_style"
    description: str = (
        "按群记下大家对你的长期说话习惯要求，或在遇到自己改不了的后台程序问题时向管理员提交待修反馈。"
        "只在纯粹属于本群聊天表达层、写进提示词后确实能照做的长期要求（如说话语气、怎么称呼、回复长短、避开某话题、少发或不发某类话）"
        "才用 propose 记下来等管理员拍板，确认前只说已记下待管理员确认，绝不承诺已经改好。"
        "遇到自己手里没有权限改的后台代码逻辑、自动收表情包筛选、识图规则或功能故障，严禁用 propose 走形式，"
        "必须改用 report_bug（issue 写具体待改问题，reason 写群友原话）发给管理员转代码维护，并如实告诉群友这需要维护者改代码，现在还没生效。"
        "若只是刚发出去的某张图库表情不合适，不要用本工具，直接调用 ling_sticker（action 填 ban）永久禁用那张图。"
        "要是原来提意见的人随后澄清取消，用 withdraw 填提议 id 撤掉未确认的提议。"
        "管理员私聊同意或拒绝用 approve / reject 填 id，直接加习惯用 add 填 group 和 rule，查已有要求用 list。")
    parameters: dict = field(default_factory=lambda: PARAMETERS)

    async def call(self, context, action, request_msg_id, rule="", reason="", feedback_from="", group="", id="", issue=""):
        chat = runtime.chat_of(context)
        msg = runtime.transcript.find(chat, request_msg_id)
        kind = chat.split(":", 2)[1]
        owners = {str(q) for q in runtime.cfg.get("style", {}).get("owner_users", runtime.cfg["owner_qq"])}
        owner_private = kind == "FriendMessage" and msg is not None and not msg.is_self and platform.user_key(msg.user_id) in owners
        if action == "list":
            rows = listing(None if owner_private else chat)
            state = {"pending": "还在等定", "active": "已生效"}
            # 11-18：管理员按群号问，列表只有群名时她答成「没有这个群」。
            return "\n".join(f"#{r['id']}「{r['group_name']}」（{platform.group_key(r['chat'])}）{model_rule(r)}（{state[r['status']]}）" for r in rows) or "现在没有调整过的说话习惯。"
        if action == "report_bug":
            if msg is None or msg.is_self:
                return "先找到反映问题的那条消息编号，再提交后台待修反馈。"
            if kind == "GroupMessage" and msg.mentions and not msg.at_self:
                return "这条消息明确 @ 了其他对象，不是在向翎反映问题，未提交反馈。"
            summary = " ".join((issue or rule).split())[:120]
            if not summary:
                return "写清楚需要维护者改代码处理的具体问题再提交反馈。"
            group_name = (runtime.group_names.get(chat) or platform.group_key(chat)) if kind == "GroupMessage" else "私聊"
            who = " ".join((feedback_from or msg.name).split())[:20] or "群友"
            raw_reason = " ".join(reason.split())[:120]
            fb = load_feedback()
            fid = str(fb["next_id"])
            fb["next_id"] += 1
            fb["items"][fid] = {
                "id": fid, "chat": chat, "group_name": group_name, "issue": summary,
                "reason": raw_reason, "requester_name": who, "requester_id": msg.user_id,
                "request_msg_id": msg.msg_id, "created_at": time.time(),
            }
            save_feedback(fb)
            if not owners:
                return f"已记下待修反馈 #{fid}，但还未配置管理员通知对象。这项涉及后台程序逻辑，目前完全没有生效。"
            why = f"（{who}说：{raw_reason}）" if raw_reason else ""
            await notify_owners(
                owners,
                f"【待改代码反馈 #{fid}】来自「{group_name}」（{who}）：{summary}{why}。"
                "这项涉及后台程序逻辑，未通过群规生效，需要维护者检查代码后再处理。",
            )
            return (f"已记成后台待修反馈（#{fid}）并发给管理员。注意：这项改动目前完全没有生效，"
                    "你不能改后台代码，回复时必须如实告诉对方这是程序逻辑问题、已转给管理员后续改代码，"
                    "绝不能承诺现在已经改好或以后不会再犯。")
        if action == "withdraw":
            data = load()
            record = data["rules"].get(id.strip().lstrip("#"))
            if (record is None or record["chat"] != chat or record["status"] != "pending"
                    or msg is None or msg.is_self or record.get("requester_id") != msg.user_id):
                return "只能按原提议者的澄清撤回本群尚未确认的提议。已处理或旧来源不明的记录不改。"
            record["status"], record["decided_at"] = "withdrawn", time.time()
            save(data)
            return f"已撤回 #{record['id']}，不再等待确认，也没有生效。"
        if action == "propose":
            if kind != "GroupMessage":
                return "只在群里按群提，私聊里不用。"
            if msg is None or msg.is_self:
                return "先找到群友当面提意见的消息编号，再提这条。"
            if msg.mentions and not msg.at_self:
                return "这条消息明确 @ 了其他对象，不是对翎的说话习惯请求，未提交。"
            if _BACKEND_RULE.search(rule or ""):
                return ("这条涉及后台程序或自动收录逻辑，群规提示词管不到，不能用 propose 走形式。"
                        "请改用 report_bug 记成待改代码反馈发给管理员，并如实告诉群友需要维护者改代码。")
            record, error = propose(chat, runtime.group_names.get(chat) or platform.group_key(chat),
                                    rule, reason, feedback_from or msg.name)
            if error:
                return error
            data = load()
            data["rules"][record["id"]].update(requester_id=msg.user_id, request_msg_id=msg.msg_id)
            save(data)
            who = record["requester_name"] or "群友"
            why = f"（{who}说：{record['reason']}）" if record["reason"] else ""
            text = (f"想在「{record['group_name']}」里调整下说话习惯 #{record['id']}：{record['rule']}{why}。"
                    f"同意就回我「同意 {record['id']}」，不行回「拒绝 {record['id']}」。")
            if not owners:
                return f"已记录待确认提议 #{record['id']}，还未配置习惯审批人，确认前不生效。"
            await notify_owners(owners, text)
            return f"已记下（#{record['id']}），管理员确认前不生效。这一轮用平常话一句说完，已记下，待管理员确认，不答应已经改了。"
        if not owner_private:
            return "只有管理员在私聊里才能确认或直接加，这次不改。"
        if action == "add":
            target = find_group(group)
            if target is None:
                return "没找到这个群，问一下管理员是哪个群（群名或群号）。"
            record, error = propose(*target, rule, "管理员直接加的", "管理员")
            if record is None:
                return error
            if record["status"] == "pending":
                record, _ = decide(record["id"], True)
            await confirm(record, owners)
            return f"#{record['id']}「{model_rule(record)}」在「{target[1]}」已生效，确认消息已经发给管理员。私聊里简单回一句就行。"
        record, error = decide(id, action == "approve")
        if error:
            return error
        if record["status"] == "active":
            await confirm(record, owners)
        result = {"active": "同意，决定照做", "rejected": "没同意，决定不改", "removed": "撤掉了，决定照旧"}[record["status"]]
        # 10-21：定了或撤掉以后都要回群反馈，不能让她判断“刚说过就不说”。
        runtime.wake(record["chat"], f"管理员刚刚拍板了你在这个群里记下的那条习惯提议 #{record['id']}：{model_rule(record)}（结果是：{result}）。"
                     "这一轮记得在群里温温和和跟大家说一声结果就好，语气柔和自然一点，不用把审批流程展开讲，有人追问时再如实说明。")
        return f"#{record['id']}：{result}，会去群里说一声。私聊里简单回管理员一句就行。"
