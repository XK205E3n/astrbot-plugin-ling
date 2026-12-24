"""管理员查运行情况（用户 11-10 定）：管理员嫌一直去翻内部文件麻烦，要直接问翎，比如「今天给 Dave 画了几张」。
只有管理员在私聊里能用，别处看不到这个工具。只读：库都用只读方式打开，再加授权检查只放行查询，
密钥类字段和向量一律读成空。返回限行数限字数。"""
import asyncio
import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from astrbot.core.agent.tool import FunctionTool

from .. import runtime

NAME = "ling_admin_query"
DBS = {"main": "transcript.db", "turns": "turns.db", "jobs": "jobs.sqlite3", "draws": "draw/draws.sqlite3", "gallery": "gallery.sqlite3",
       "stickers": "stickers.sqlite3", "memory": "memory.sqlite3", "image_memory": "image_memory.sqlite3", "archive": "archive.sqlite3"}
HIDDEN = re.compile(r"token|key|cookie|password|passwd|secret|emb|appid|app_id|webhook|dsn|auth|credential|private|sessdata", re.I)       # 列名或配置项名带这些的一律不给
SECRET_TEXT = re.compile(r"(Bearer\s+|QQBot\s+|sk-|key=|SESSDATA=|bili_jct=|DedeUserID=)[A-Za-z0-9._%=-]{6,}", re.I)
_IP_PORT = re.compile(r"\b(?!127\.0\.0\.1\b)(?!0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")
_HOME_USER = re.compile(r"/home/[^/\s\"']+")
TZ = timezone(timedelta(hours=8))
MAX_ROWS, MAX_CHARS, CELL, SECONDS = 300, 12000, 400, 15
NOTES = {
    "main.msgs": "聊天记录。chat 形如 qqbot:GroupMessage:群ID、qqbot:FriendMessage:用户ID（官方通道给的是身份 ID，不是群号和 QQ 号；更早的记录是 napcat: 开头、后面是群号或 QQ 号；群里 user_id 还是纯数字的代表还没说话对齐的旧 QQ 号，napcat:FriendMessage: 开头的是还没对齐的旧私聊）。data 是 JSON：name（群名片）、nick（QQ 昵称）、user_id、text、is_self（翎自己说的）、images、files、reply_to、withdrawn",
    "turns.turns": "每一轮的决策记录。data 是 JSON：reason 为什么醒、new 新消息、tools[{tool,args,result,seconds}]、model_calls[{provider,kind,seconds,error_type}]、raw 原稿、segments 发出的、error、deferred、pipeline_version、thinking",
    "draws.draws": "画图。user 是请求人（官方通道是身份 ID），name 请求人名字，session 是聊天，state 有 queued/drawing/ready/failed/rejected，size 带 +gif 是动图，delivered 发出没有",
    "jobs.jobs": "长任务。state、label、plan、report、created/started",
    "gallery.sends": "相册发出的图", "stickers.sends": "表情包发出记录", "memory.notes": "记忆笔记，active=1 在用",
}


def is_admin_chat(chat: str) -> bool:
    kind, _, uid = chat.rpartition(":")
    if not kind.endswith(":FriendMessage"):
        return False
    from .. import platform
    if platform.is_official(chat, runtime.cfg):
        return platform.is_owner(uid, runtime.cfg)    # 官方私聊是 openid，经映射表对管理员
    return uid in {str(q) for q in runtime.cfg.get("owner_qq", [])}


def cst(t):
    return datetime.fromtimestamp(float(t), TZ).strftime("%m-%d %H:%M:%S") if t is not None else None


def today(days_ago=0):
    start = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days_ago)
    return start.timestamp()


def connect():
    root = runtime.data_dir
    db = sqlite3.connect((root / DBS["main"]).resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False)
    for alias, rel in DBS.items():
        if alias != "main" and (root / rel).is_file():
            db.execute("ATTACH DATABASE ? AS " + alias, ((root / rel).resolve().as_uri() + "?mode=ro",))
    db.create_function("cst", 1, cst)
    db.create_function("today", 0, today)
    db.create_function("today", 1, today)

    def authorize(action, arg1, arg2, dbname, trigger):
        if action == sqlite3.SQLITE_READ:
            return sqlite3.SQLITE_IGNORE if arg2 and HIDDEN.search(arg2) else sqlite3.SQLITE_OK
        return sqlite3.SQLITE_OK if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE) else sqlite3.SQLITE_DENY
    db.set_authorizer(authorize)
    return db


def _scrub(text: str) -> str:
    text = SECRET_TEXT.sub(r"\1***", text)
    text = _IP_PORT.sub("<server-ip>", text)
    return _HOME_USER.sub("~", text)


def cell(value):
    if isinstance(value, bytes):
        return f"<{len(value)} 字节>"
    if isinstance(value, str):
        value = _scrub(value)
        return value if len(value) <= CELL else value[:CELL] + f"…（共 {len(value)} 字）"
    return value


def run_sql(sql: str, limit: int) -> dict:
    db = connect()
    deadline = time.monotonic() + SECONDS
    db.set_progress_handler(lambda: time.monotonic() > deadline, 10000)
    try:
        cursor = db.execute(sql)
        rows = cursor.fetchmany(limit + 1)
        columns = [d[0] for d in cursor.description or []]
    finally:
        db.close()
    out = {"columns": columns, "rows": [[cell(v) for v in r] for r in rows[:limit]], "more_rows": len(rows) > limit}
    text = json.dumps(out, ensure_ascii=False)
    while len(text) > MAX_CHARS and out["rows"]:
        out["rows"].pop()
        out["more_rows"] = out["cut_for_length"] = True
        text = json.dumps(out, ensure_ascii=False)
    return out


def schema() -> dict:
    db = connect()
    db.set_authorizer(None)
    try:
        tables = {}
        for alias in [r[1] for r in db.execute("PRAGMA database_list")]:
            for (name,) in db.execute(f"SELECT name FROM {alias}.sqlite_master WHERE type='table' AND name NOT LIKE '%fts%'"):
                columns = [c[1] for c in db.execute(f"PRAGMA {alias}.table_info({name})") if not HIDDEN.search(c[1])]
                tables[f"{alias}.{name}"] = {"columns": columns, **({"说明": NOTES[f"{alias}.{name}"]} if f"{alias}.{name}" in NOTES else {})}
    finally:
        db.close()
    # 11-10 写测试时踩到：strftime 给的是文字，和数字时间比永远不成立，查出来是空的，所以给现成的 today()
    return {"tables": tables, "用法": "表名写成 库名.表名，main 是聊天记录库。时间是 Unix 秒，cst(时间) 换成北京时间，"
            "today() 是北京时间今天零点，today(1) 是昨天零点，都是数字可以直接比。JSON 字段用 json_extract(data,'$.name')，数组用 json_each。"}


def masked(value, name=""):
    if isinstance(value, dict):
        return {k: masked(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [masked(v, name) for v in value]
    if HIDDEN.search(name) and value:
        return "***"
    return _scrub(value) if isinstance(value, str) else value


def config() -> dict:
    cmd = json.loads((runtime.data_dir.parent.parent / "cmd_config.json").read_text(encoding="utf-8-sig"))
    return {"ling_core": masked(runtime.cfg),
            "模型": [{k: p.get(k) for k in ("id", "model", "provider_source_id", "custom_extra_body", "enable")} for p in cmd.get("provider", [])],
            "模型接入": [{k: s.get(k) for k in ("id", "timeout", "enable")} for s in cmd.get("provider_sources", [])]}


async def logs(hours: int) -> dict:
    proc = await asyncio.create_subprocess_exec("journalctl", "-u", "ling-bot", "--since", f"{hours} hours ago", "--no-pager", "-o", "short-iso",
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    stdout, _ = await asyncio.wait_for(proc.communicate(), 30)
    lines = [_scrub(x)[:300] for x in stdout.decode("utf-8", "replace").splitlines() if "[WARN]" in x or "[ERRO]" in x]
    return {"warn_and_error_lines": len(lines), "latest": lines[-60:]}


@dataclass
class AdminQueryTool(FunctionTool):
    name: str = NAME
    description: str = ("管理员私聊问你运行情况、记录、统计或配置时用，只读。先用 schema 看有哪些库、表和字段，再用 sql 写一条 SELECT 查。"
                        "config 看去掉密钥的配置，logs 看最近的警告和报错。时间都是 Unix 秒，用 cst(时间) 换成北京时间，today() 是今天零点。"
                        "查到什么照实说，查不到、字段为空或结果被截断就直说，不要猜数。")
    parameters: dict = field(default_factory=lambda: {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["schema", "sql", "config", "logs"]},
        "request_msg_id": {"type": "string", "description": "管理员这一轮问你的那条消息编号"},
        "sql": {"type": "string", "description": "action=sql 时的一条 SELECT 语句"},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "description": "最多返回几行，默认 50"},
        "hours": {"type": "integer", "minimum": 1, "maximum": 168, "description": "logs 看最近几小时，默认 6"}},
        "required": ["action", "request_msg_id"]})

    async def call(self, context, action, request_msg_id="", sql="", limit=50, hours=6):
        chat = runtime.chat_of(context)
        who = runtime.transcript.find(chat, request_msg_id)
        if not is_admin_chat(chat) or who is None or who.user_id != chat.rpartition(":")[2] or request_msg_id not in runtime.request_messages.get():
            return "只有管理员在私聊里当面问的时候能查，这次没查。"
        try:
            if action == "schema":
                result = await asyncio.to_thread(schema)
            elif action == "config":
                result = config()
            elif action == "logs":
                result = await logs(hours)
            else:
                result = await asyncio.to_thread(run_sql, sql, limit)
        except sqlite3.DatabaseError as error:
            return f"查询没成：{error}。只能写一条只读的 SELECT，表名写成 库名.表名，先用 schema 看字段。"
        except (OSError, TimeoutError, ValueError) as error:
            return f"没读到：{type(error).__name__} {error}"
        return json.dumps(result, ensure_ascii=False, default=str)
