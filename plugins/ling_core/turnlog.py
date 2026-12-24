"""每一轮的决策记录：为什么醒、看了哪些新消息、调了什么工具、想了什么、最后说了什么（或不说）。
给后台「对话与决策」页面看（列表只给摘要，完整记录点开再取）。"""
from __future__ import annotations

import json
import statistics
import re
import sqlite3
import time
from pathlib import Path

from astrbot.core.agent.hooks import BaseAgentRunHooks


class ToolRecorder(BaseAgentRunHooks):
    """挂在工具循环上，记下这一轮每次工具调用的参数和结果。"""

    def __init__(self):
        self.calls: list[dict] = []
        self.model_calls: list[dict] = []
        self.aliases: dict[str, str] = {}

    async def on_tool_start(self, run_context, tool, tool_args):
        def resolve(value):
            match = re.fullmatch(r"#?(m[0-9]+)(#[1-9][0-9]*)?", value.strip())
            if match and match.group(1) in self.aliases:
                return self.aliases[match.group(1)] + (match.group(2) or "")
            return value.strip()

        for key in ("request_msg_id", "source_msg_id", "msg_id", "character_msg_ids", "source"):   # source：存档工具，11-08 m2 没换成真编号
            if key in tool_args and isinstance(tool_args[key], str):
                tool_args[key] = ",".join(resolve(part) for part in tool_args[key].split(","))
        # AstrBot 4.29.3 按顺序执行工具；start/end 的参数字典可能不是同一个。
        from .tools.progress import progress_turn
        state = progress_turn.get()
        if state and tool.name != "ling_progress":
            state.in_flight += 1
        self._started = time.monotonic()
        self.calls.append({"tool": tool.name, "args": dict(tool_args),
                           "stage": "started", "result": "", "seconds": None})

    async def on_tool_end(self, run_context, tool, tool_args, tool_result):
        from .tools.progress import progress_turn
        state = progress_turn.get()
        if state and tool.name != "ling_progress":
            state.in_flight = max(0, state.in_flight - 1)
        text = "".join(getattr(c, "text", "") for c in getattr(tool_result, "content", None) or [])
        self.calls[-1].update(result=text, result_chars=len(text), result_scope="tool_return_text",
                              stage="returned", is_error=getattr(tool_result, "isError", None),
                              seconds=round(time.monotonic() - self._started, 4))


def tool_messages(contexts) -> list[dict]:
    """保存实际交给模型的工具文字；非文字部分只记类型，不复制媒体字节。"""
    results = []
    for message in contexts:
        data = message if isinstance(message, dict) else message.model_dump()
        if data["role"] == "tool":
            content = data["content"]
            if isinstance(content, list):
                content = [p if p["type"] == "text" else {"type": p["type"], "omitted": True} for p in content]
            results.append({"tool_call_id": data.get("tool_call_id", ""), "content": content})
    return results


LIGHT = ("id", "started", "reason", "model", "seconds", "shadow", "error", "deferred", "segments", "quote_preview",
         "mentions", "filtered_old_targets", "filtered_repeated_lines", "pipeline_version")


def summary(record: dict) -> dict:
    """后台列表用的摘要。11-07 实测一页 40 轮的完整记录有 1.2–1.6MB，八成是系统提示和原始输入，切换群聊会卡。"""
    return {**{k: record[k] for k in LIGHT if k in record},
            "drafts": len(record.get("drafts") or []), "delivery": (record.get("delivery") or {}).get("status", ""),
            "new": [{k: m.get(k) for k in ("id", "time", "name", "text")} | {"forward": bool(m.get("forward_text"))}
                    for m in record.get("new") or []],
            "tools": [{k: c.get(k) for k in ("tool", "args", "stage", "seconds", "is_error")} for c in record.get("tools") or []]}


class TurnLog:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("create table if not exists turns (chat text, started real, data text)")
        self.db.execute("create index if not exists turns_chat on turns (chat, started)")

    def add(self, chat: str, started: float, record: dict) -> int:
        cursor = self.db.execute("insert into turns values (?, ?, ?)", (chat, started, json.dumps(record, ensure_ascii=False)))
        self.db.commit()
        return cursor.lastrowid

    def delivery(self, turn_id: int, data: dict) -> None:
        self.db.execute("update turns set data=json_set(data,'$.delivery',json(?)) where rowid=?",
                        (json.dumps(data), turn_id))
        self.db.commit()

    def chats(self) -> list[dict]:
        rows = self.db.execute("select chat, count(*) n, max(started) last from turns group by chat order by last desc").fetchall()
        name = lambda r: json.loads(self.db.execute("select data from turns where chat=? and started=?",  # noqa: E731
                                                    (r["chat"], r["last"])).fetchone()[0]).get("group_name", "")
        return [{"chat": r["chat"], "turns": r["n"], "last": r["last"], "name": name(r)} for r in rows]

    def timing_hint(self, chat, provider, shadow):
        """只取同聊天、同模型、同模式最近完成的数字。校准按预测产生到首条最终确认的时间算。"""
        rows = self.db.execute("""select json_extract(data,'$.seconds'),json_extract(data,'$.model_calls'),
            json_extract(data,'$.progress.estimates'),json_extract(data,'$.delivery'),
            (select json_group_array(json_object('tool',json_extract(t.value,'$.tool'),'seconds',json_extract(t.value,'$.seconds')))
             from json_each(data,'$.tools') t)
            from turns where chat=? and json_extract(data,'$.model')=? and json_extract(data,'$.shadow')=?
            and not json_extract(data,'$.deferred') and coalesce(json_extract(data,'$.error'),'')=''
            and json_array_length(data,'$.segments')>0 order by started desc limit 30""",(chat,provider,int(shadow)))
        samples = {}
        def add(key,value):
            if isinstance(value,(int,float)) and value >= 0:
                samples.setdefault(key,[]).append(float(value))
        errors = {}
        for seconds,calls,est,delivery,tools in rows:
            ts = json.loads(tools or '[]')
            add("含工具整轮" if ts else "直接回答整轮", seconds)
            for t in ts:add(t.get('tool'),t.get('seconds'))
            for c in json.loads(calls or '[]'):
                if not c.get('error_type'):add("模型"+str(c.get('kind')),c.get('seconds'))
            d=json.loads(delivery or '{}')
            final_ack=next((s['ack_at'] for s in d.get('requests',[])[d.get('progress_request_count',0):]
                            if s.get('ok') and s.get('ack_at')),None)
            for p in json.loads(est or '[]'):
                if final_ack and p.get('remaining') and final_ack>=p['at']:
                    errors.setdefault(p['kind'],[]).append(final_ack-p['at']-sum(p['remaining'])/2)
        parts=[f"{k}中位{statistics.median(v):.1f}秒(n={len(v)})" for k,v in samples.items()]
        parts.extend(f"{k}实际剩余减预测中点的中位差{statistics.median(v):+.1f}秒(n={len(v)})" for k,v in errors.items())
        answer=samples.get("模型answer",[])
        return ("，".join(parts) or "暂无同类样本"), tuple(answer)

    def page(self, chat: str, before: float, limit: int, after: float = 0) -> list[dict]:
        rows = self.db.execute("select rowid, started, data from turns where chat=? and started<? and started>? "
                               "order by started desc limit ?", (chat, before, after, limit))
        return [{"id": r["rowid"], "started": r["started"], **json.loads(r["data"])} for r in rows]

    def full(self, turn_id: int) -> dict | None:
        row = self.db.execute("select started, data from turns where rowid=?", (turn_id,)).fetchone()
        return {"id": turn_id, "started": row["started"], **json.loads(row["data"])} if row else None

    def shadow_lines(self, chat: str, since: float) -> list[str]:
        """Bounded unsent candidates; real sends come from the transcript instead."""
        rows = self.db.execute("select data from turns where chat=? and started>? "
                               "and json_extract(data,'$.shadow')=1 order by started desc limit 40", (chat, since))
        records = [json.loads(raw) for (raw,) in rows]
        return [line for record in reversed(records) for _, lines in record.get("segments", []) for line in lines][-120:]

    def draft_context(self, chat: str, since: float) -> str:
        """影子草稿只供去重，不冒充已经发生的对话。"""
        lines = self.shadow_lines(chat, since)[-12:]
        if not lines:
            return ""
        rendered = []
        for line in lines:
            line = line[:220]
            while len(json.dumps(line, ensure_ascii=False)) > 220:
                line = line[:-1]
            rendered.append(json.dumps(line, ensure_ascii=False))
        return ("试运行去重参照：以下候选从未发给群友，不是聊天历史，他们的后话不是对候选的回应。"
                "没有新增意思时别再选同一旧话题或重复同一个梗。新的明确提问仍按当前问题处理。\n"
                + "\n".join(rendered))
