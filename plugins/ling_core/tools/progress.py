"""一轮任务的耗时预测和进度消息。"""
import asyncio
import json
import math
import time
from statistics import median
from contextvars import ContextVar
from dataclasses import dataclass, field

import astrbot.api.message_components as Comp
from astrbot.core.agent.tool import FunctionTool
from .. import grounding, output, runtime
from ..mode import is_shadow

MIN_USEFUL_LEAD = 3.0


@dataclass
class Progress:
    chat: str
    answer_samples: tuple = ()
    model_since: float | None = None
    target: str = ""
    requester: str = ""
    input_at: float = 0
    sent: list[str] = field(default_factory=list)
    requests: list[dict] = field(default_factory=list)
    estimates: list[dict] = field(default_factory=list)
    timer: asyncio.TimerHandle | None = None
    refresh_task: asyncio.Task | None = None
    refreshes: list[dict] = field(default_factory=list)
    notifications: set = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False
    send_failed: bool = False
    in_flight: int = 0
    background: bool = False   # 这轮开了后台任务，做完会另外叫醒她

    def needs_update(self, messages) -> bool:
        return bool(messages) and (not self.sent or any(
            m.user_id == self.requester or m.reply_to == self.target for m in messages))

    def cancel_timer(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None

    async def finish(self):
        self.closed = True
        self.cancel_timer()
        if self.refresh_task and not self.refresh_task.done() and self.refreshes[-1]["status"] == "requested":
            self.refresh_task.cancel()
        if self.refresh_task:
            await asyncio.gather(self.refresh_task, return_exceptions=True)
        if self.notifications:
            await asyncio.gather(*self.notifications)

    def refresh_after_input(self, chat_messages, arrived, timing, generate):
        """让同一模型与重想并行重估；结果先准备好时撤回未发的通知。"""
        if not self.estimates or self.sent or self.send_failed or self.closed:
            return
        msg = next((m for m in chat_messages if m.msg_id == self.target), None)
        if msg is None or msg.meme_offer or is_shadow(self.chat, runtime.cfg) or not progress_tool.active:
            return
        previous = self.estimates[-1]
        relevant = [m for m in arrived if m.user_id == msg.user_id or m.reply_to == msg.msg_id]
        if not relevant:
            return
        image_count = sum(len(m.images) + len(m.forward_images) for m in relevant)
        elapsed = time.time() - previous["at"]
        if not image_count and elapsed < previous["remaining"][1]:
            return
        self.cancel_timer()
        if self.refresh_task and not self.refresh_task.done() and self.refreshes[-1]["status"] == "requested":
            self.refresh_task.cancel()
        record = {"at": time.time(), "source_ids": [m.msg_id for m in relevant], "images": image_count,
                  "previous_remaining": previous["remaining"], "elapsed_since_estimate": round(elapsed, 2),
                  "request_id": msg.msg_id, "status": "requested"}
        self.refreshes.append(record)
        request = {"原任务": msg.spoken_text or msg.text, "已等待秒数": round(time.time()-msg.time, 1),
                   "上次估计": previous["remaining"], "距上次估计秒数": round(elapsed, 1),
                   "追加图片数": image_count, "补充原话": [m.spoken_text or "" for m in relevant],
                   "当前聊天耗时参考": timing}
        async def refresh():
            try:
                resp = await asyncio.wait_for(generate(json.dumps(request,ensure_ascii=False)), timeout=8)
                if resp.role == "err":
                    raise ValueError("provider error")
                result = json.loads(resp.completion_text)
                bounds, plan = result["remaining"], result["plan"]
                if (not isinstance(bounds,list) or len(bounds)!=2 or not isinstance(plan,str) or
                    any(type(v) not in (int,float) or not math.isfinite(v) or v<0 for v in bounds)):
                    raise ValueError("invalid revised estimate")
                if self.closed or self.estimates[-1] is not previous:
                    record["status"] = "superseded"
                    return
                record["status"] = "estimated"
                await self.assess(msg,plan,bounds,"rethink")
            except asyncio.CancelledError:
                record["status"] = "answer_ready" if self.closed else "superseded"
                raise
            except Exception as exc:
                record.update(status="unavailable",error_type=type(exc).__name__)
        self.refresh_task = asyncio.create_task(refresh())

    async def assess(self, msg, plan, remaining, kind):
        now = time.time()
        self.cancel_timer()
        began = time.monotonic()
        threshold = max(0, runtime.cfg.get("progress_threshold_seconds", 15))
        low, high = sorted(max(0, v) for v in remaining)
        elapsed = max(0.0, now - msg.time)
        proposal = {"at": now, "request_id": msg.msg_id, "kind": kind, "remaining": [low, high],
                    "elapsed": round(elapsed, 2), "threshold": threshold, "useful": bool(plan.strip())}
        self.estimates.append(proposal)
        if self.sent or self.send_failed:
            proposal["decision"] = "already_handled"
            return "估计已更新，这项任务不用再通知。"
        self.target, self.requester, self.input_at = msg.msg_id, msg.user_id, msg.time
        if not plan.strip() or not progress_tool.active or is_shadow(self.chat, runtime.cfg):
            proposal["decision"] = "no_notice"
            return "这次不发进度，继续完成任务。"
        if elapsed + low >= threshold and low >= MIN_USEFUL_LEAD:
            proposal["decision"] = "send"
            await self.notify(msg, plan, proposal, runtime.request_messages.get())
            return "进度已发，继续完成任务。" if self.sent else "进度未发，继续完成任务。"
        # 临界和低估的情况先工作。到期仅在仍有实际等待价值时提示。
        proposal["decision"] = "work_first"
        seen = runtime.request_messages.get()
        def check():
            self.timer = None
            residual = (low + high) / 2 - (time.monotonic() - began)
            if self.in_flight and self.answer_samples:
                residual = max(residual, median(self.answer_samples))  # 工具之后还需一次模型答复。
            elif self.model_since is not None:
                age = time.perf_counter() - self.model_since
                tail = [s - age for s in self.answer_samples if s > age]
                if len(tail) >= 2:
                    residual = max(residual, median(tail))
            if residual >= MIN_USEFUL_LEAD and not self.closed and not self.send_failed:
                task = asyncio.create_task(self.notify(msg, plan, proposal, seen))
                self.notifications.add(task)
                task.add_done_callback(self.notifications.discard)
        if elapsed < threshold or high >= MIN_USEFUL_LEAD:
            self.timer = asyncio.get_running_loop().call_later(max(0.0, threshold - elapsed), check)
        return "先做，后续步骤或预计剩余时间有变化时可以重新估计。"

    async def notify(self, msg, plan, proposal, seen):
        def needed():
            return (not self.closed and self.estimates[-1] is proposal and progress_tool.active
                    and not is_shadow(self.chat, runtime.cfg)
                    and not any(m.time > msg.time and not m.is_self and m.msg_id not in seen
                                and (m.user_id == msg.user_id or m.reply_to == msg.msg_id)
                                for m in runtime.transcript.recent(self.chat)))
        async with self.lock:
            await self._send(msg, plan, proposal, needed)

    async def _send(self, msg, plan, proposal, needed):
        if self.sent or self.send_failed or not needed():
            return
        lines = [v.strip() for v in plan.splitlines() if v.strip()]
        if len(lines) > 2:
            lines = [lines[0], " ".join(lines[1:])]
        try:
            public = [line for _, group in output.parse("\n".join(lines)) for line in group]
            public = [line for line in public if not grounding.risk_parts(line)]
            for i, line in enumerate(public):
                parts = [Comp.Plain(line)]
                if i == 0:
                    parts.insert(0, Comp.Reply(id=msg.msg_id))
                if not await runtime.send(self.chat, parts, line, reply_to=msg.msg_id, metrics=self.requests,
                                          still_needed=needed):
                    proposal["notice"] = "skipped"
                    return
                self.sent.append(line)
            proposal["notice"] = "sent" if self.sent else "skipped"
        except Exception as exc:
            self.send_failed = True
            proposal["notice"] = type(exc).__name__  # 通知失败也继续原任务。


progress_turn: ContextVar[Progress | None] = ContextVar("ling_progress", default=None)
ETA_FIELD = {"type":"array", "items":{"type":"number", "minimum":0}, "minItems":2, "maxItems":2,
             "description":"自己估从现在到给结果还要几秒，给上下界。明显快或慢就粗估。跨通知阈值时再细估，算上后面的模型回合。估计仅供内部判断。"}
LOOKUP_FIELDS = {
    "request_msg_id": {"type":"string","description":"当前任务请求的消息编号，如 m2。"},
    "remaining_seconds": ETA_FIELD,
    "plan": {"type":"string","description":"提前告知对请求人有用时，用自己的话写想告诉他的一句。旁聊、无需通知或工作接近完成就填空串。这句会原样发给他：只说要做的事，不写工具、区名和编号。"},
}


async def assess(context, request_msg_id, plan, remaining_seconds, kind):
    turn = progress_turn.get()
    if turn is None:
        return "没有聊天任务。"
    chat = runtime.chat_of(context)
    if chat != turn.chat:
        return "任务不属于当前会话。"
    target = request_msg_id or turn.target
    if not target or target not in runtime.request_messages.get():
        return "没有可通知的当前请求。"
    msg = runtime.transcript.find(chat, target)
    if not msg or msg.is_self or (msg.mentions and not msg.at_self):
        return "这条消息没有把任务交给你。"
    if not remaining_seconds or len(remaining_seconds) != 2:
        return "没有新的耗时估计，继续当前任务。"
    return await turn.assess(msg, "" if msg.meme_offer else plan, remaining_seconds, kind)


@dataclass
class ProgressTool(FunctionTool):
    name: str = "ling_progress"
    description: str = ("估一下任务要花多久，看值不值得先跟找你的人说一声。做多步计算、分析或改计划时主动估算耗时，不用每轮都调用。"
                        "把你知道的工作量和实际花的时间一起考虑，参数 text 为空就表示你判断没必要通知。工具可能不会真发消息，你继续做事就行。")
    parameters: dict = field(default_factory=lambda: {"type":"object","properties":{
        "request_msg_id":LOOKUP_FIELDS["request_msg_id"],"text":LOOKUP_FIELDS["plan"],"remaining_seconds":ETA_FIELD},
        "required":["request_msg_id","text","remaining_seconds"]})

    async def call(self, context, request_msg_id, text, remaining_seconds=None):
        return await assess(context,request_msg_id,text,remaining_seconds,"analysis")


progress_tool = ProgressTool()


async def before_lookup(context, request_msg_id, plan, remaining_seconds=None, kind="lookup"):
    turn = progress_turn.get()
    if turn and turn.chat != runtime.chat_of(context):
        return "任务不属于当前会话，本次没有查询。"
    if turn and not runtime.request_messages.get():
        return ""  # 后台唤起没有请求人，不为此发送进度。
    if turn and request_msg_id:
        if request_msg_id not in runtime.request_messages.get():
            return "请求编号不在当前轮次，本次没有查询。"
        msg = runtime.transcript.find(turn.chat, request_msg_id)
        if not msg or msg.is_self or (msg.mentions and not msg.at_self):
            return "请求属于其他对象，本次没有查询。"
    await assess(context,request_msg_id,plan,remaining_seconds,kind)
    return ""
