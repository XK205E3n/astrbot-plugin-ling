"""Read-only current-chat timing summaries; raw messages and prompts never leave this module."""
import json
import math
import sqlite3
import statistics
import time
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone

from astrbot.core.agent.tool import FunctionTool
from .. import runtime


def measured(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def summary(values):
    values = sorted(v for v in values if measured(v))
    if not values:
        return {"n": 0, "median_seconds": None, "p95_seconds": None}
    return {"n": len(values), "median_seconds": round(statistics.median(values), 4),
            "p95_seconds": round(values[math.ceil(.95 * len(values)) - 1], 4)}


def complete_sum(count, values):
    return sum(values) if count is not None and count == len(values) and all(measured(v) for v in values) else None


def read_stats(path, chat, since, limit):
    # SELECT only numeric/status fields. Never select data, raw, input, arguments or exception messages.
    sql = """select rowid,started,
        coalesce(json_extract(data,'$.pipeline_version'),'v3.3') as version,
        json_extract(data,'$.model') as model,
        json_extract(data,'$.shadow') as shadow,
        json_extract(data,'$.seconds') as prepare,
        length(coalesce(json_extract(data,'$.error'),''))>0 as error,
        json_extract(data,'$.deferred') as deferred,
        json_extract(data,'$.raw')='[不说]' as silent,
        json_extract(data,'$.model_calls') as calls,
        json_extract(data,'$.delivery') as delivery,
        json_array_length(data,'$.tools') as tool_count,
        (select json_group_array(json_extract(t.value,'$.seconds')) from json_each(data,'$.tools') t) as tool_times,
        json_array_length(data,'$.grounding_checks') as grounding_count,
        (select json_group_array(json_extract(g.value,'$.seconds')) from json_each(data,'$.grounding_checks') g) as grounding_times,
        json_extract(data,'$.scope_check.seconds') as scope_seconds
        from turns where chat=? and started>=? order by started desc,rowid desc limit ?"""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(sql, (chat, since, limit + 1)).fetchall()
    groups = defaultdict(list)
    recent = []
    for row in rows[:limit]:
        groups[(row["version"], row["shadow"], row["model"])].append(row)
    output = []
    for (version, shadow, model), selected in groups.items():
        calls = defaultdict(list)
        tools, checks, scopes, requests, first = [], [], [], [], []
        for row in selected:
            for call in json.loads(row["calls"] or "[]"):
                calls[(call.get("provider", ""), call.get("kind", "unknown"))].append(call)
            tools.append(complete_sum(row["tool_count"], json.loads(row["tool_times"])))
            checks.append(complete_sum(row["grounding_count"], json.loads(row["grounding_times"])))
            scopes.append(row["scope_seconds"])
            delivery = json.loads(row["delivery"] or "{}")
            sends = delivery.get("requests", [])
            requests.extend(sends)
            acknowledgements = [s["ack_at"] for s in sends if s.get("ok") and measured(s.get("ack_at"))]
            last_input = delivery.get("progress_input_at") or delivery.get("last_input_at")
            latency = min(acknowledgements) - last_input if acknowledgements and measured(last_input) else None
            if measured(latency):
                first.append(latency)
            else:
                latency = None
            final_sends = sends[delivery.get("progress_request_count", 0):]
            final_ack = next((s["ack_at"] for s in final_sends if s.get("ok") and measured(s.get("ack_at"))), None)
            recent.append({"first_final_ack_seconds": final_ack - last_input if final_ack is not None and measured(last_input) else None, "turn": row["rowid"], "started_utc": datetime.fromtimestamp(row["started"], timezone.utc).isoformat(),
                           "pipeline": version, "mode": "shadow" if shadow else "live" if shadow is not None else "unknown",
                           "prepare_seconds": row["prepare"] if measured(row["prepare"]) else None, "first_reply_ack_seconds": latency,
                           "send_status": delivery.get("status", "unmeasured"),
                           "media_unavailable": delivery.get("media_unavailable"),
                           "send_acknowledgements": sum(bool(x.get("ok")) for x in sends)})
        output.append({"pipeline": version, "mode": "shadow" if shadow else "live" if shadow is not None else "unknown",
                       "model": model, "turns": len(selected), "errors": sum(bool(r["error"]) for r in selected),
                       "deferred": sum(bool(r["deferred"]) for r in selected), "silent": sum(bool(r["silent"]) for r in selected),
                       "prepare": summary(r["prepare"] for r in selected),
                       "llm_calls": [{"provider": provider, "kind": kind, "duration": summary(c.get("seconds") for c in values),
                                      "errors": sum(bool(c.get("error_type")) for c in values)}
                                     for (provider, kind), values in calls.items()],
                       "tool_totals": {**summary(tools), "sample_unit": "turn",
                           "recorded_calls": complete_sum(len(selected), [r["tool_count"] for r in selected])},
                       "grounding_totals": {**summary(checks), "sample_unit": "turn",
                           "recorded_calls": complete_sum(len(selected), [r["grounding_count"] for r in selected])},
                       "scope_check": summary(scopes),
                       "first_reply_ack": summary(first), "send_wait": summary(s.get("queued_seconds") for s in requests),
                       "send_api": summary(s.get("api_seconds") for s in requests),
                       "send_gap": summary(s.get("gap_after_previous_request_seconds") for s in requests),
                       "send_attempts": len(requests), "send_acknowledgements": sum(bool(s.get("ok")) for s in requests)})
    return {"sample_turns": min(len(rows), limit), "older_matching_turns_omitted": len(rows) > limit,
            "groups": output, "recent": sorted(recent, key=lambda r: r["turn"], reverse=True)[:5]}


@dataclass
class RuntimeStatsTool(FunctionTool):
    name: str = "ling_runtime_stats"
    description: str = (
        "群友问你的请求速度、回复速度或运行状况时，去查查当前聊天的数字统计。"
        "只返回耗时、数量和状态，不返回原始消息、提示词、密钥或其他聊天。"
        "照工具给出的样本数、时间范围、版本和模式来解释。字段缺了就别猜着补上。"
        "LLM完整响应耗时把网络和内部重试都算进去了，别把它当成首字延迟或者纯生成TPS。")
    parameters: dict = field(default_factory=lambda: {"type": "object", "properties": {
        "hours": {"type": "integer", "minimum": 1, "maximum": 168, "description": "最近多少小时，默认24"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "最近多少轮，默认30"}
    }})

    async def call(self, context, hours=24, limit=30):
        if not self.active:
            return "运行统计工具已关闭。"
        now = time.time()
        since = now - min(max(hours, 1), 168) * 3600
        try:
            result = read_stats(runtime.data_dir / "turns.db", runtime.chat_of(context), since, min(max(limit, 1), 100))
        except (sqlite3.Error, OSError):
            return "当前聊天的统计暂不可读，没有可确认的速度数据。"
        result.update(scope="当前聊天已保存的轮次。当前尚未完成这一轮不在统计内",
                      window_start_utc=datetime.fromtimestamp(since, timezone.utc).isoformat(),
                      window_end_utc=datetime.fromtimestamp(now, timezone.utc).isoformat(),
                      notes=["n=0/null表示缺少测量，不能当零耗时。旧记录没有的新字段不补猜。",
                             "prepare是开始处理至生成候选，不含调度排队与发送。",
                             "tool_totals和grounding_totals的n是测量轮数，不是调用次数。次数看recorded_calls，0就是该样本没有调用。",
                             "LLM调用耗时含网络、提供商内部重试，不含工具执行。不提供TTFT或推理TPS。",
                             "first_reply_ack是任务请求（一般回复用最近一条纳入消息）至首条平台确认，可含进度。recent的first_final_ack_seconds单列首条最终答复确认耗时。",
                             "send_wait含跨群排队和间隔等待。send_api是平台发送调用耗时。",
                             "工具耗时只到工具返回为止，不一定包含生图等异步后台任务。",
                             "未完成或中断的发送记录只列已确认部分，0确认不代表一定没发出。",
                             "这不是提供商账单或HTTP请求计数。宿主内部的额外修正请求未必覆盖。",
                             "阶段可能重叠，不能相减推断网络/排队根因。这里只代表这批样本。"])
        return json.dumps(result, ensure_ascii=False)
