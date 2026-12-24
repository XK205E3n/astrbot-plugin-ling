"""翎画图：后台排队，画好后叫醒，由媒体行送出。"""
from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import httpx
from openai import APIError
import astrbot.api.message_components as Comp
from astrbot.core import logger
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.exceptions import ProviderNotFoundError

from .. import platform, runtime, session
from ..mode import is_shadow
from .draw_provider import DrawError, ImagesProvider, SIZES, shrink_for_chat, to_reference
from .draw_store import Store
from .gallery import read_gallery

KEEP_SECONDS = 14 * 86400
DELIVERY_FALLBACK = 180
TZ = timezone(timedelta(hours=8))
AI_CHAN_REGISTRY = Path(__file__).resolve().parents[1] / "assets/ai_chan.json"
FULL_IDENTITY, HEAD_IDENTITY = "ling-sheet-07-proportion-baseline", "ling-sheet-43-head"
PLAIN_TALK = "用温和自然的口气说明实际生成结果就好，不编造亲手拿笔作画的过程。需要解释失败原因或被追问时，可以如实讲服务状态、内容审核、额度限制或重试情况，拿不准的原因就不乱猜啦。"
REVISE_PROMPT = ("这段画图要求执行时出错（{error}），请写得更清楚具体，保留原意，不加入新元素。"
                 "只输出改写后的要求：{prompt}")
_KIND_ROLES = {"identity": "角色“翎”的形象参考（长相、身材、银灰短发以此为准{clothes}）",
               "wardrobe": "翎的服装参考（衣服、鞋和随身包以此为准）", "hair": "翎的发型参考（按要求挑一种）",
               "makeup": "翎的妆容参考（按要求挑一种）", "accessories": "翎的饰品参考（耳饰、项链、戒指）",
               "expression": "翎的表情参考（按要求挑一种）", "pose": "翎的动作参考（按要求挑一种）", "place": "场景参考（背景按这个地方画）"}
_PART_ROLES = {"views": "三视图（长相、发型、服装和标志特征）", "faces": "表情设定（脸、发型和表情）",
               "outfit": "服装设定（衣服细节）", "props": "配件设定（耳、尾、鞋、徽记）"}
_CHAT_ROLES = {"角色": "照外貌、发型、服装画", "物件": "把这个东西照原样放进画面", "地点": "背景画成这个地方",
               "画风": "整张画的笔触、色调、光影照这张来，不把图里的人物和东西画进画面"}
_SELF_WORDS = re.compile(r"你自己|(?<!迷)你(?!们|家)|(?<!小)翎")


def split_ids(text):
    return [x.strip() for x in text.split(",") if x.strip()]


def busy(rows):
    return [{"给": r["name"], "提交": datetime.fromtimestamp(r["created"], TZ).strftime("%H:%M"),
             "content": r["prompt"].split("要求：")[-1][:80]} for r in rows]


def season(month):
    return "春" if 3 <= month <= 5 else "夏" if 6 <= month <= 9 else "秋" if month in (10, 11) else "冬"


def references():
    return [p for p in read_gallery() if p["kind"] == "reference"]


def ordered_refs(ids, refs, sheets, has_base):
    ling = [i for i in ids if i not in sheets]
    by_id = {p["id"]: p for p in refs}
    if any(i not in by_id for i in ling):
        raise DrawError("参考图编号不对，先查 references 或 ai_chan 再画")
    # 10-19 A/H 轮、高清测试：sheet-07 的衣服会带偏；有衣服图或底图时改用 sheet-43 头像。
    if FULL_IDENTITY in ling and (has_base or any(by_id[i]["reference_kind"] == "wardrobe" for i in ling)):
        if HEAD_IDENTITY in by_id:
            ling = list(dict.fromkeys(HEAD_IDENTITY if i == FULL_IDENTITY else i for i in ling))
    ling.sort(key=lambda i: list(_KIND_ROLES).index(by_id[i].get("reference_kind") or "identity"))
    ai = [i for i in ids if i in sheets]
    chars = list(dict.fromkeys(sheets[i][0]["id"] for i in ai))
    ai.sort(key=lambda i: (chars.index(sheets[i][0]["id"]), list(_PART_ROLES).index(sheets[i][1]["part"])))
    return ai, ling


def chat_roles(text):
    items = re.split(r"[|;；\n]+", text) if re.search(r"[|;；\n]", text) else re.split(r"[,，、\s]+", text)
    return [(p[0].strip(), p[1].strip() if len(p) > 1 else "") for x in items if x.strip()
            for p in [re.split(r"[:：]", x, maxsplit=1)]]


def short_desc(text):
    # 10-19：多名相似发色的角色会串，附上一句已有特征帮助区分。
    text = re.sub(r"^(?:这是)?一?[张幅]?[^，。,]{0,16}?(?:插画|照片|图片|图)[，,]\s*(?:画面中|描绘|展示)?了?", "", text)
    return re.split(r"[。！？\n]", text, maxsplit=1)[0].strip()[:48]


def anchor_self(full_prompt):
    header, marker, request = full_prompt.partition("\n要求：")
    match = re.search(r"第(\d+)张图是(?:角色“翎”的形象参考|翎的)", header)
    return header + marker + _SELF_WORDS.sub(f"第{match[1]}张图里的角色（翎）", request) if marker and match else full_prompt


def image_prompt(prompt, has_base, ling_kinds, descs=(), roles=(), ai=(), people=0):
    parts = []
    if has_base:
        parts.append("第1张图是要修改的原图，保留构图、人物姿势和动作、背景和画风，只改要求改的部分")
    pose = "。不要照搬参考图的姿势、动作和构图" if has_base else ""
    first_chat = 1 + int(has_base)
    for i, desc in enumerate(descs):
        kind, note = roles[i] if i < len(roles) else ("", "")
        role = _CHAT_ROLES.get(kind, "角色照外貌发型画，物件和地点按要求使用，画风只学风格不画内容")
        parts.append(f"第{first_chat + i}张图是聊天参考{('「' + desc + '」') if desc else ''}（{role}，{note}{pose}）")
    # 10-19 E 轮：最后一张误指到翎的衣服图；地点照片的白天也压过了夜晚霓虹画风。
    if len(descs) >= 2:
        last = first_chat + len(descs) - 1
        prompt = re.sub(r"最后(?:一|那)张", f"第{last}张", prompt)
        parts.append(f"要求中的图序号指聊天图第{first_chat}到第{last}张，各角色各画一次，发色相近也分开，不画成翎")
    if {"画风", "地点"} <= {r for r, _ in roles}:
        parts.append("地点只取建筑和地形，时间、天气、光线和色调以画风参考为准")
    index = first_chat + len(descs)
    for name in dict.fromkeys(n for n, _, _ in ai):
        first = index
        for n, part, look in ai:
            if n == name:
                parts.append(f"第{index}张图是角色「{name}」的{_PART_ROLES[part]}" + (f"，特征：{look}" if index == first else "") + pose)
                index += 1
        parts.append(f"第{first}到第{index - 1}张都是同一个角色「{name}」，只画一次")
    if ai:
        parts.append("设定图的标题、文字、白底排版不要画入画面。不同角色的长相、发色、耳尾、服装和配件各画各的")
    ling_first = index
    clothes = "，这张里的衣服不用，衣服看服装参考" if "wardrobe" in ling_kinds else "" if has_base else "和服装"
    for kind in ling_kinds:
        parts.append(f"第{index}张图是" + _KIND_ROLES[kind].format(clothes=clothes) + (pose if kind != "place" else ""))
        index += 1
    persons = len([k for k in ling_kinds if k != "place"])
    if persons >= 2:
        parts.append(f"第{ling_first}到第{ling_first + persons - 1}张都是同一个人翎，画面里翎只画一次")
    if people:
        parts.append(f"画面里一共{people}个人，不要多画、漏画或重复画同一个人")
    return anchor_self("。".join(parts) + "。\n要求：" + prompt) if parts else prompt


PARAMETERS = {"type": "object", "properties": {
    "action": {"type": "string", "enum": ["generate", "references", "ai_chan", "recent", "resend", "status"]},
    "request_msg_id": {"type": "string", "description": "generate 必填，让你画图的那条消息编号。合规重画也填原消息编号"},
    "prompt": {"type": "string", "minLength": 1, "maxLength": 8000, "description": "画面要求。改图首次用对方原话，不描述底图。retry_of 时写合规画面"},
    "reference_ids": {"type": "string", "description": "references/ai_chan 查到的 id，逗号分隔。画翎带长相，按季节、场合选衣服及所需发型等。改图保留衣服就不带衣服，动作照底图就不带动作图"},
    "use_quoted_image": {"type": "boolean", "description": "用请求消息 reply_to 指向的图作底图"},
    "source_msg_id": {"type": "string", "description": "指定底图消息，msg_id#n 取第 n 张。不填时使用请求引用的图"},
    "character_msg_ids": {"type": "string", "description": "聊天参考消息，逗号分隔。msg_id 取全部剩余图，msg_id#n 取第 n 张。与底图同消息会跳过底图"},
    "chat_roles": {"type": "string", "description": "按聊天参考顺序写角色/物件/地点/画风，用竖线分隔。可写物件:红方巾，系脖子上|地点:天台"},
    "people": {"type": "integer", "minimum": 1, "maximum": 30, "description": "画面总人数，含翎"},
    "size": {"type": "string", "enum": list(SIZES)},
    "hd": {"type": "boolean", "description": "仅对方明确要高清、壁纸或打印时开。提升画质，尺寸仍是标准尺寸"},
    "animated": {"type": "boolean", "description": "对方要动图或 GIF 时开。要等一分钟左右，画出来比静态图小，帧数固定，开了就不用 hd"},
    "retry_of": {"type": "string", "description": "仅收到合规重画通知后填原 draw_id，每个原任务只能一次"},
    "draw_id": {"type": "string", "description": "resend 填 recent 的编号。status 可按编号查，不填查当前聊天最近任务"}}, "required": ["action"]}


@dataclass
class DrawTool(FunctionTool):
    name: str = "ling_draw"
    description: str = ("结合前后几句对话判断对方是不是真想让你画图或改图（顺着刚才的话让你画，没 @ 你也是在找你，反过来就算带了 @，要是只是聊起图片、问看法或者群友之间开玩笑，也不是让你动手画），如果只是想找现成的角色图就用相册工具。这是调用模型生成图片，不是亲手绘画或现实拍照。画翎之前先用 references 挑好参考图，画 AI 娘先用 ai_chan 查设定图，查完直接调 generate 就好，中间不用先停下来回话。每个 AI 娘通常带上 views，细节按需要带 faces/outfit/props。第一次改图时，prompt 里直接保留对方的原话，「你」和「翎」的叫法原样留着就行。画对方本人得有聊天里给的照片，分不清用哪张就先温和问一句。提交之后用自己的话轻轻告诉对方已经开始画啦，别说成已经画好了，也别重复提交。就算以前画过差不多的题材，这次的新请求也照常画，能不能画成看生成结果才知道。status 只用来查进度，不会重新画，recent 查本聊天 14 天内的图，resend 用来重发。画出来的图是作品，不算现实照片或亲身经历。")
    parameters: dict = field(default_factory=lambda: PARAMETERS)
    def start(self):
        self.root = runtime.data_dir / "draw"
        for name in ("refs", "results"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self._store = Store(self.root / "draws.sqlite3")
        self._lock, self._wake, self._fallbacks = asyncio.Lock(), asyncio.Event(), set()
        self._worker = asyncio.create_task(self._run())

    async def close(self):
        tasks = [self._worker, *self._fallbacks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._store.close()

    async def call(self, context, action="generate", prompt="", reference_ids="", request_msg_id="", source_msg_id="",
                   use_quoted_image=False, character_msg_ids="", chat_roles="", people=0, size="1024x1024", hd=False,
                   retry_of="", draw_id="", animated=False) -> str:
        if not self.active:
            return "画图工具已停用。"
        chat, cfg = runtime.chat_of(context), runtime.cfg["draw"]
        try:
            if action == "status":
                labels = {"queued": "排队中", "drawing": "生成中", "ready": "图片已生成", "failed": "失败", "rejected": "请求被拒绝", "expired": "文件已过期"}
                rows = self._store.status(chat, draw_id)
                return json.dumps({"tasks": [{"id": r["id"], "state": labels[r["state"]],
                                              "created": datetime.fromtimestamp(r["created"], TZ).isoformat()} for r in rows],
                                   "note": "图片已生成不代表已发送或对方已看到。没有任务就如实说没有。"}, ensure_ascii=False)
            if action == "references":
                now = datetime.now(TZ)
                refs = [{"id": p["id"], "kind": p["reference_kind"], "scene": p.get("scene", ""), "content": p.get("content", ""),
                         "season": next((n for k, n in zip(("spring", "summer", "autumn", "winter"), "春夏秋冬") if f"-{k}-" in p["id"]), "")} for p in references()]
                return json.dumps({"references": refs, "date": now.strftime("%Y-%m-%d %H:%M"), "season": season(now.month),
                                   "max_images": cfg["max_references"], "下一步": "按要求、季节和场合挑图，再 generate。"}, ensure_ascii=False)
            if action == "ai_chan":
                registry = json.loads(AI_CHAN_REGISTRY.read_text("utf-8"))
                chars = [{**{k: c[k] for k in ("id", "name", "brand", "aliases", "look", "lore")},
                          "sheet_ids": [s["id"] for s in c["sheets"]]} for c in registry["characters"]]
                return json.dumps({"characters": chars, "sheet_parts": _PART_ROLES, "credit": registry["credit"],
                                   "max_images": cfg["max_references"], "下一步": "查询外貌和梗就自然回答。要画就挑设定图，再 generate。"}, ensure_ascii=False)
            if action == "recent":
                rows = self._store.recent(chat, time.time() - KEEP_SECONDS)
                return json.dumps({"drawings": [{"draw_id": r["id"], "time": datetime.fromtimestamp(r["created"], TZ).strftime("%m-%d %H:%M"),
                                                "content": r["prompt"].split("要求：")[-1][:80]} for r in rows],
                                   "还在画": busy(self._store.pending(chat)), "下一步": "按时间和内容回答，不念编号。选中用 resend。还在画的画好会自动发。"}, ensure_ascii=False)
            if action == "resend":
                row = self._ready(chat, draw_id)
                if not await runtime.send(chat, [Comp.Image.fromFileSystem(str(self._path(draw_id)))], self._shown(row)):
                    return "影子模式只记录了重发候选，没有实际发送。"
                self._store.update(draw_id, delivered=1)
                return "图已重新发出，配一句话就好。这是画的图，不是照片。"
            if not retry_of and ":GroupMessage:" in chat:
                msg = runtime.transcript.find(chat, request_msg_id)
                if msg is None or msg.is_self or request_msg_id not in runtime.request_messages.get():
                    return "没有本轮群友的画图请求，未提交。"
                if msg.mentions and not msg.at_self:
                    return "这条请求指向其他对象，未提交。"
            if is_shadow(chat, runtime.cfg):
                return "影子模式：本轮只记录画图意图，没有排队或生成图片。"
            if not cfg["api_key"]:
                raise DrawError("画图服务还没配置好，暂时不能画")
            async with self._lock:
                return await self._submit(chat, cfg, request_msg_id, prompt, reference_ids, source_msg_id, use_quoted_image,
                                          character_msg_ids, chat_roles, people, size, hd, retry_of, animated)
        except (DrawError, OSError) as exc:
            return f"这次没画：{exc}。告诉对方实际情况，图没读到就请重发，别编原因。" + PLAIN_TALK

    async def _submit(self, chat, cfg, request, prompt, ids, source, use_quoted, characters, roles, people, size, hd, retry, animated=False):
        original = self._store.get(retry) if retry else None
        event = "retry:" + retry if retry else request
        if retry and (not original or original["session"] != chat or original["state"] != "rejected" or original["event"].startswith("retry:")):
            raise DrawError("这张不能再重画，告诉对方画不了")
        old = self._store.find(chat, event)
        if old:
            return f"这条请求已处理（{old['id']}，{old['state']}），不要重复画。"
        msg = runtime.transcript.find(chat, request) if not retry else None
        if not retry and msg is None:
            raise DrawError("找不到让你画图的那条消息，先确认消息编号")
        user, name = (original["user"], original["name"]) if retry else (msg.user_id, msg.name)
        ahead = self._store.pending_count(chat)
        drawing = busy(self._store.pending(chat))
        if not retry and platform.user_key(user) not in cfg["unlimited_users"] and any(limit and used >= limit for limit, used in (
                (cfg["per_user_24h"], self._store.used_since(time.time() - 86400, user=user)),
                (cfg["per_chat_24h"], self._store.used_since(time.time() - 86400, session=chat)))):
            raise DrawError("已达到24小时画图限额，暂时不能继续画")
        if hd and not cfg.get("hd_enabled", True):
            raise DrawError("高清生图已关闭，可以按普通画质画")
        cooldown = cfg.get("cooldown_seconds", 0)
        if not retry and platform.user_key(user) not in cfg["unlimited_users"] and cooldown and self._store.used_since(time.time() - cooldown, session=chat):
            raise DrawError(f"同一聊天的生图间隔为 {cooldown} 秒，请稍后再画")
        taken = {}
        if retry:
            head, sep, _ = original["prompt"].rpartition("\n要求：")
            full = anchor_self(head + sep + prompt if sep else prompt)
            paths, size, request = json.loads(original["refs"]), original["size"], original["request"]
        else:
            base = source or msg.reply_to
            if use_quoted and not base:
                raise DrawError("没找到引用的图，请对方说明改哪张")
            images, descs, taken = await self._images(chat, base, characters)
            sheets = {s["id"]: (c, s) for c in json.loads(AI_CHAN_REGISTRY.read_text("utf-8"))["characters"] for s in c["sheets"]}
            refs = references()
            ai, ling = ordered_refs(list(dict.fromkeys(split_ids(ids))), refs, sheets, bool(base))
            if len(images) + len(ai) + len(ling) > cfg["max_references"]:
                raise DrawError(f"参考图最多 {cfg['max_references']} 张，删掉用不上的再画")
            by_id = {p["id"]: p for p in refs}
            images.extend(to_reference((runtime.data_dir / "gallery" / f).read_bytes()) for f in
                          [sheets[i][1]["file"] for i in ai] + [by_id[i]["file"] for i in ling])
            full = image_prompt(prompt, bool(base), [by_id[i].get("reference_kind") or "identity" for i in ling], descs,
                                chat_roles(roles), [(sheets[i][0]["name"], sheets[i][1]["part"], sheets[i][0]["look"]) for i in ai], people)
            size = size + ("+gif" if animated else "@" + cfg["hd_quality"] if hd else "")
            paths = []
        row = self._store.insert(session=chat, user=user, name=name, event=event, request=request, prompt=full, size=size, refs=paths)
        if not retry:
            try:
                for i, data in enumerate(images):
                    path = f"refs/{row['id']}-{i}.png"
                    (self.root / path).write_bytes(data)
                    paths.append(path)
                self._store.update(row["id"], refs=json.dumps(paths))
            except OSError:
                self._store.update(row["id"], state="failed")
                raise
        self._wake.set()
        # 11-10：对方连着挑两处毛病，她第一张已经两处都改了，又为另一句开了一张，第二张画好后像是重复发
        return json.dumps({"draw_id": row["id"], "ahead": ahead, "chat_images": taken, **({"之前提交还在画": drawing} if drawing else {}),
                           "结果": (f"在画了，前面还有 {ahead} 张。" if ahead else "在画了。") + ("动图要一分钟左右。" if "+gif" in size else "")
                                   + ("之前那几张也会照常画好发出，对方要的是同一张的话，跟对方说清楚会收到几张。" if drawing else ""),
                           "下一步": "用自己的话让对方知道已经动手，不复述画面，别说成已完成，不重复调用。取图数和对方说的不符要说明。"}, ensure_ascii=False)

    async def _images(self, chat, base, characters):
        specs = split_ids(characters)
        cache, captions, used, images, descs, taken = {}, {}, {}, [], [], {}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as client:
            for spec, is_base in ([(base, True)] if base else []) + [(s, False) for s in specs]:
                msg_id, _, nth = spec.partition("#")
                if msg_id not in cache:
                    msg = runtime.transcript.find(chat, msg_id)
                    if not msg or not msg.images:
                        raise DrawError(f"消息 {msg_id} 没有读到图，请重发")
                    data = []
                    try:
                        for url in msg.images:
                            if not url:
                                data.append(None)
                                continue
                            if url.startswith("http"):              # 还没存到本地（images.store 后台进行中）
                                async with client.get(url) as response:
                                    response.raise_for_status()
                                    data.append(to_reference(await response.read()))
                            else:
                                data.append(to_reference(Path(url).read_bytes()))
                    except (aiohttp.ClientError, TimeoutError, OSError, DrawError) as exc:
                        raise DrawError(f"消息 {msg_id} 的图没读全，请重发") from exc
                    cache[msg_id] = data
                    descriptions = re.findall(r"\[图片(?:[：:]([^\]]*)|未读取)?\]", msg.text)
                    captions[msg_id] = [short_desc(x) for x in descriptions] + [""] * len(data)
                data = cache[msg_id]
                remaining = [i for i in range(len(data)) if i not in used.get(msg_id, set())]
                indices = [int(nth) - 1] if nth else remaining[:1] if is_base or specs.count(spec) > 1 else remaining
                if not indices or any(i < 0 or i >= len(data) for i in indices):
                    raise DrawError(f"消息 {msg_id} 没有那么多张图，请确认用哪张")
                if any(data[i] is None for i in indices):
                    raise DrawError(f"消息 {msg_id} 中指定的图片未读取，无法用作本次参考")
                used.setdefault(msg_id, set()).update(indices)
                images.extend(data[i] for i in indices)
                if not is_base:
                    descs.extend(captions[msg_id][i] for i in indices)
                    taken[msg_id] = taken.get(msg_id, 0) + len(indices)
        return images, descs, taken

    def _path(self, draw_id):
        return next((p for p in (self.root / "results").glob(f"{draw_id}.*")), None)

    def file(self, chat, draw_id):
        """本聊天画好的图的文件路径（存档工具用）；找不到抛 DrawError。"""
        self._ready(chat, draw_id)
        return self._path(draw_id)

    def _ready(self, chat, draw_id):
        row = self._store.get(draw_id)
        if not row or row["session"] != chat or row["state"] != "ready" or row["created"] < time.time() - KEEP_SECONDS or not self._path(draw_id):
            raise DrawError("这张图找不到了，先用 recent 看看还有哪些")
        return row

    @staticmethod
    def _shown(row):
        return "[图片：翎生成的" + ("动图 " if "+gif" in row["size"] else " ") + row["prompt"].split("要求：")[-1][:20] + "]"

    async def resolve(self, chat, draw_id):
        if not self.active:
            return None
        try:
            row = self._ready(chat, draw_id)
        except DrawError:
            return None
        return Comp.Image.fromFileSystem(str(self._path(draw_id))), self._shown(row)

    async def _run(self):
        while True:
            self._wake.clear()
            for ident in self._store.expire(time.time() - KEEP_SECONDS):
                for path in [*(self.root / "results").glob(f"{ident}.*"), *(self.root / "refs").glob(f"{ident}-*")]:
                    path.unlink(missing_ok=True)
            for row in self._store.queued():
                if self.active and not is_shadow(row["session"], runtime.cfg):
                    await self._process(row)
            try:
                await asyncio.wait_for(self._wake.wait(), 3600)
            except TimeoutError:
                pass

    async def _generate(self, row, refs, provider, cfg):
        prompt, rejected, errors = row["prompt"], 0, 0
        size, _, quality = row["size"].partition("@")
        animated, size = size.endswith("+gif"), size.removesuffix("+gif")
        while True:
            try:
                return await provider.generate(prompt, size, refs, quality=quality or "medium", timeout=cfg["hd_timeout_seconds"] if quality else None,
                                               animated=animated)
            except DrawError as exc:
                if exc.rejected:
                    rejected += 1
                    if rejected >= cfg["same_prompt_attempts"]:
                        raise
                elif quality:
                    quality = ""  # 10-19：高清失败先退 medium，不先改提示词。
                else:
                    errors += 1
                    if errors >= cfg["rewrite_attempts"]:
                        raise
                    head, sep, request = prompt.rpartition("\n要求：")
                    provider_id = runtime.cfg["provider_id"] or runtime.context.get_using_provider(row["session"]).meta().id
                    session.current.set(session.session_id(row["session"]))      # OpenCode 要按对话的 session 头
                    try:
                        result = await runtime.context.llm_generate(chat_provider_id=provider_id,
                            prompt=REVISE_PROMPT.format(error=exc.code, prompt=request if sep else prompt))
                        if result.role != "err" and result.completion_text.strip():
                            prompt = anchor_self(head + sep + result.completion_text.strip())
                    except (APIError, httpx.HTTPError, TimeoutError, ProviderNotFoundError, ValueError):
                        logger.warning("[ling_draw] 改写没完成，沿用原要求再画")
                await asyncio.sleep(cfg["delay_seconds"])

    async def _process(self, row):
        self._store.update(row["id"], state="drawing")
        cfg = runtime.cfg["draw"]
        provider = ImagesProvider(cfg["base_url"], cfg["api_key"], model=cfg["model"], timeout=cfg["timeout_seconds"])
        try:
            refs = [(self.root / p).read_bytes() for p in json.loads(row["refs"])]
            result = shrink_for_chat(await self._generate(row, refs, provider, cfg))
            ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}[result.mime]
            (self.root / f"results/{row['id']}.{ext}").write_bytes(result.data)
        except asyncio.CancelledError:
            self._store.update(row["id"], state="failed", error="中途停止")
            raise
        except (DrawError, OSError, ValueError, httpx.HTTPError) as exc:
            rejected = isinstance(exc, DrawError) and exc.rejected
            self._store.update(row["id"], state="rejected" if rejected else "failed", error=str(exc))
            reason = (f"第一轮因为内容审核没通过被拦下来了，请把暴露、性暗示或血腥细节去掉或改温和一些，允许偏离原要求，用 generate(retry_of={row['id']}, request_msg_id={row['request']}) 换成合规画面再试一轮，要是实在没法改就直接坦率说画不了。"
                      if rejected and not row["event"].startswith("retry:") else "合规重画仍因内容审核没通过被拦下来，这张画不了，按请求坦率说明实际理由，拿不准的就不乱编，不再重画啦。" if rejected
                      else f"画图时出了点岔子（{exc.code if isinstance(exc, DrawError) else type(exc).__name__}），这张没生成出来，温和告诉对方稍后再喊你画就好。")
            runtime.wake(row["session"], f"你答应帮 {row['name']} 生成的图（{row['prompt'].split('要求：')[-1][:80]}）这次没画成，记得回复 #{row['request']}。{reason}" + PLAIN_TALK)
            return
        finally:
            await provider.close()
        self._store.update(row["id"], state="ready")
        logger.info(f"[ling_draw] {row['id']} 请求 {row['size']}，画好 {result.width}x{result.height}")
        runtime.wake(row["session"], f"你答应帮 {row['name']} 生成的图已经画好啦：[图 draw:{row['id']}]。记得标上回复 #{row['request']}，用你自己的话轻轻告诉他一声，再把上面那行 [图 draw:{row['id']}] 原样单独写一行，把图发出去吧。" + PLAIN_TALK)
        task = asyncio.create_task(self._fallback(row))
        self._fallbacks.add(task)
        task.add_done_callback(self._fallbacks.discard)

    async def _fallback(self, row):
        if not self.active or is_shadow(row["session"], runtime.cfg):
            return
        await asyncio.sleep(DELIVERY_FALLBACK)
        for attempt in range(2):
            if not self.active or is_shadow(row["session"], runtime.cfg):
                return
            if self._store.get(row["id"])["delivered"]:
                return
            try:
                if await runtime.send(row["session"], [Comp.Reply(id=row["request"]), Comp.Image.fromFileSystem(str(self._path(row["id"])))], self._shown(row), reply_to=row["request"]):
                    self._store.update(row["id"], delivered=1)
                return
            except (OSError, RuntimeError, TimeoutError):
                logger.warning(f"[ling_draw] {row['id']} 补发失败（{attempt + 1}）")
                await asyncio.sleep(30)
