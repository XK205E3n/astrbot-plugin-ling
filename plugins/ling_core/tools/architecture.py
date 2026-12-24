"""Allowlisted self-inspection: public architecture source for everyone, plus scrubbed admin-only persona/prompts/env/logs/turns."""
from __future__ import annotations

import asyncio
import hashlib
import json
import platform
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from astrbot.core.agent.tool import FunctionTool
from .. import runtime
from ..mode import is_shadow

ROOT = Path(__file__).resolve().parents[1]
TZ = timezone(timedelta(hours=8))
SENSITIVE_KEY = re.compile(
    r"token|key|cookie|password|passwd|secret|emb|appid|app_id|webhook|dsn|auth|credential|private|sessdata", re.I)
_BEARER_OR_KEY = re.compile(r"(Bearer\s+|QQBot\s+|sk-|key=|SESSDATA=|bili_jct=|DedeUserID=)[A-Za-z0-9._%=-]{6,}", re.I)
_IP_PORT = re.compile(r"\b(?!127\.0\.0\.1\b)(?!0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")
_HOME_USER = re.compile(r"/home/[^/\s\"']+")
_SECTIONS = ("", "overview", "persona", "prompts", "env", "logs", "turns")
_MAX_OUTPUT_CHARS = 14000


def scrub_text(text: str) -> str:
    """去掉日志、提示词片段或配置字符串中的凭据、公私网 IP 和服务器用户名路径。"""
    text = _BEARER_OR_KEY.sub(r"\1***", text)
    text = _IP_PORT.sub("<server-ip>", text)
    return _HOME_USER.sub("~", text)


def mask_value(value, name: str = ""):
    if isinstance(value, dict):
        return {k: mask_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_value(v, name) for v in value]
    if SENSITIVE_KEY.search(name) and value not in ("", None, [], {}):
        return "***"
    return scrub_text(value) if isinstance(value, str) else value


def _safe_files(paths) -> dict[str, Path]:
    return {p.relative_to(ROOT).as_posix(): p for p in paths
            if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(ROOT)}


def sources() -> dict[str, Path]:
    """所有人可只读查看的公开源码与说明清单。"""
    return _safe_files([*ROOT.rglob("*.py"), ROOT / "assets/architecture.md", ROOT / "assets/changelog.md"])


def admin_sources() -> dict[str, Path]:
    """仅管理员本人当面要求时开放只读的自查扩展文件清单。"""
    assets = list((ROOT / "assets").glob("*.json")) if (ROOT / "assets").is_dir() else []
    return _safe_files([*ROOT.rglob("*.py"), ROOT / "assets/architecture.md", ROOT / "assets/changelog.md",
                        ROOT / "assets/persona.md", ROOT / "_conf_schema.json", *assets])


def is_admin_request(chat: str, request_msg_id: str) -> bool:
    """确认本轮请求消息来自管理员本人（兼容 QQ 官方身份 ID 映射和传统 QQ 号）。"""
    req_ctx = getattr(runtime, "request_messages", None)
    req_ids = req_ctx.get() if req_ctx else frozenset()
    if not request_msg_id or request_msg_id not in req_ids:
        return False
    transcript = getattr(runtime, "transcript", None)
    who = transcript.find(chat, request_msg_id) if transcript else None
    if who is None or getattr(who, "is_self", False):
        return False
    from .. import platform as qq_platform
    return qq_platform.is_owner(str(getattr(who, "user_id", "")), getattr(runtime, "cfg", {}))


def _paginate(text: str, start_line: int, lines: int, limit_lines: int = 160) -> dict:
    all_lines = text.splitlines()
    start = max(1, int(start_line or 1))
    count = min(max(1, int(lines or 80)), limit_lines)
    selected = all_lines[start - 1:start - 1 + count]
    body = "\n".join(f"{i}: {line}" for i, line in enumerate(selected, start))
    truncated = len(body) > _MAX_OUTPUT_CHARS or (start - 1 + len(selected) < len(all_lines))
    return {
        "total_lines": len(all_lines),
        "start_line": start,
        "end_line": start + len(selected) - 1 if selected else start - 1,
        "content": body[:_MAX_OUTPUT_CHARS],
        "truncated": truncated,
    }


def _repo_persona() -> tuple[str, str]:
    path = ROOT / "assets/persona.md"
    return (path.read_text("utf-8"), hashlib.sha256(path.read_bytes()).hexdigest()) if path.is_file() else ("", "")


async def _read_persona() -> tuple[str, str, bool]:
    repo_text, repo_sha = _repo_persona()
    ctx = getattr(runtime, "context", None)
    pm = getattr(ctx, "persona_manager", None) if ctx else None
    pid = getattr(runtime, "cfg", {}).get("persona_id", "ling")
    if pm is not None:
        try:
            obj = await pm.get_persona(pid)
            live_text = getattr(obj, "system_prompt", "") or ""
            if live_text:
                live_sha = hashlib.sha256(live_text.encode("utf-8")).hexdigest()
                return live_text, "persona_manager", (live_sha == repo_sha if repo_sha else True)
        except Exception:
            pass
    return repo_text, "assets/persona.md", True


def _tool_list_text() -> str:
    try:
        from . import ALL
    except Exception:
        return ""
    return "\n\n".join(f"### {t.name} ({'启用' if t.active else '停用'})\n{scrub_text(t.description)}" for t in ALL)


async def _prompt_parts() -> tuple[dict[str, str], str, bool]:
    from .. import prompt as prompt_mod
    persona_text, persona_src, matches_repo = await _read_persona()
    sp_ctx = getattr(runtime, "current_system_prompt", None)
    live_sys = scrub_text(sp_ctx.get()) if sp_ctx else ""
    parts = {
        "persona": persona_text,
        "before_speaking": prompt_mod.BEFORE_SPEAKING,
        "output_rules": prompt_mod.OUTPUT_RULES,
        "evidence_rules": prompt_mod.EVIDENCE_RULES,
        "interject_hint": prompt_mod.INTERJECT_HINT,
        "last_check": prompt_mod.LAST_CHECK,
        "self_facts": f"{prompt_mod.SELF_FACTS}\n{prompt_mod.DEEPSEEK_FACT}",
        "system_prompt": live_sys or "当前没有活跃轮次的完整系统提示词快照，请改查各分段或 part=all。",
        "tools": _tool_list_text(),
    }
    ordered = ("persona", "before_speaking", "output_rules", "evidence_rules", "interject_hint", "last_check", "self_facts", "tools")
    parts["all"] = "\n\n".join(f"=== {k} ===\n{parts[k]}" for k in ordered if parts[k])
    return parts, persona_src, matches_repo


def _read_env(chat: str) -> dict:
    cfg = getattr(runtime, "cfg", {})
    try:
        from . import ALL
        active_tools = [t.name for t in ALL if t.active]
    except Exception:
        active_tools = []
    data_dir = getattr(runtime, "data_dir", None)
    models = {}
    if data_dir is not None:
        cmd_path = Path(data_dir).parent.parent / "cmd_config.json"
        try:
            cmd = json.loads(cmd_path.read_text(encoding="utf-8-sig"))
            models = {
                "providers": [{k: p.get(k) for k in ("id", "model", "provider_source_id", "custom_extra_body", "enable")}
                              for p in cmd.get("provider", [])],
                "provider_sources": [{k: s.get(k) for k in ("id", "timeout", "enable")}
                                     for s in cmd.get("provider_sources", [])],
                "platforms": [{k: pl.get(k) for k in ("id", "type", "enable")}
                              for pl in cmd.get("platform", [])],
            }
        except (OSError, ValueError):
            models = {}
    official_id = cfg.get("official", {}).get("platform_id", "qqbot")
    channel = "qq_official" if str(chat).startswith(f"{official_id}:") else "legacy"
    return {
        "os": platform.system(),
        "python_version": platform.python_version(),
        "channel": channel,
        "current_chat_kind": chat.split(":", 2)[1] if ":" in chat else "",
        "current_chat_shadow": is_shadow(chat, cfg),
        "active_tools": active_tools,
        "host_tools": cfg.get("host_tools", []),
        "python_sandbox_enabled": cfg.get("sandbox", {}).get("enabled", False),
        "long_job_enabled": cfg.get("sandbox", {}).get("job_enabled", False),
        "ling_core_config": mask_value(cfg),
        "models": mask_value(models),
        "admin_files": sorted(admin_sources()),
    }


async def _read_logs(hours: int) -> dict:
    h = min(max(int(hours or 6), 1), 168)
    try:
        proc = await asyncio.create_subprocess_exec(
            "journalctl", "-u", "ling-bot", "--since", f"{h} hours ago", "--no-pager", "-o", "short-iso",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), 15)
    except (OSError, TimeoutError) as exc:
        return {"hours": h, "error": f"日志暂时不可读：{type(exc).__name__}"}
    raw_lines = [scrub_text(line) for line in stdout.decode("utf-8", "replace").splitlines()]
    warns = [line[:300] for line in raw_lines if "[WARN]" in line or "[ERRO]" in line or "Traceback" in line]
    return {
        "hours": h,
        "total_lines": len(raw_lines),
        "warn_and_error_count": len(warns),
        "latest_warns_and_errors": warns[-50:],
        "latest_lines": [line[:240] for line in raw_lines[-20:]],
    }


def _read_turns(chat: str, limit: int) -> dict:
    lim = min(max(int(limit or 10), 1), 20)
    data_dir = getattr(runtime, "data_dir", None)
    if data_dir is None:
        return {"turns": []}
    turns_db = Path(data_dir) / "turns.db"
    if not turns_db.is_file():
        return {"turns": []}
    with closing(sqlite3.connect(turns_db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT rowid, started, data FROM turns WHERE chat=? ORDER BY started DESC, rowid DESC LIMIT ?",
                          (chat, lim)).fetchall()
    out = []
    for rowid, started, raw_json in rows:
        d = json.loads(raw_json or "{}")
        dlv = d.get("delivery") or {}
        tools = [{
            "tool": t.get("tool"),
            "args": mask_value(t.get("args")),
            "stage": t.get("stage"),
            "seconds": t.get("seconds"),
            "is_error": t.get("is_error"),
        } for t in (d.get("tools") or [])]
        out.append({
            "turn_id": rowid,
            "time_cst": datetime.fromtimestamp(float(started), TZ).strftime("%m-%d %H:%M:%S"),
            "pipeline_version": d.get("pipeline_version"),
            "model": d.get("model"),
            "seconds": d.get("seconds"),
            "shadow": d.get("shadow"),
            "reason": scrub_text(str(d.get("reason") or ""))[:160],
            "tools": tools,
            "raw": scrub_text(str(d.get("raw") or ""))[:400],
            "segments": [[seg[0], [scrub_text(line)[:200] for line in seg[1]]] for seg in (d.get("segments") or [])],
            "delivery_status": dlv.get("status"),
            "media_unavailable": dlv.get("media_unavailable"),
            "error": scrub_text(str(d.get("error") or ""))[:200],
            "deferred": d.get("deferred"),
        })
    return {"chat_kind": chat.split(":", 2)[1] if ":" in chat else "", "count": len(out), "turns": out}


@dataclass
class ArchitectureTool(FunctionTool):
    name: str = "ling_architecture"
    description: str = (
        "只读查看你自己的架构源码、说明、人设、提示词、运行环境配置、报错日志和当前聊天记录轮次。"
        "公开模式（不填 request_msg_id）可读插件源码、architecture.md 和 changelog.md，也可列出当前能力。"
        "当管理员本人在群里或私聊当面问你要人设正文、完整提示词、运行配置、日志或近期轮次时，"
        "填入管理员那条消息的编号 request_msg_id 并选对应 section（persona、prompts、env、logs、turns）或读取 assets/persona.md，查到后可如实发给他。"
        "非管理员不能读取或外发这些信息，返回内容一律不包含密钥、Cookie 或服务器地址。")
    parameters: dict = field(default_factory=lambda: {"type": "object", "properties": {
        "section": {"type": "string", "enum": list(_SECTIONS),
                    "description": "空或 overview 为架构总览，persona/prompts/env/logs/turns 仅管理员本人当面可查"},
        "part": {"type": "string",
                 "description": "section=prompts 时指定段落：summary/persona/before_speaking/output_rules/evidence_rules/interject_hint/last_check/self_facts/system_prompt/tools/all"},
        "path": {"type": "string", "description": "要读的文件相对路径"},
        "request_msg_id": {"type": "string", "description": "管理员当面索要人设、提示词、运行配置、日志或轮次时填他的消息编号"},
        "start_line": {"type": "integer", "minimum": 1},
        "lines": {"type": "integer", "minimum": 1, "maximum": 160},
        "hours": {"type": "integer", "minimum": 1, "maximum": 168, "description": "section=logs 时查最近几小时，默认 6"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "section=turns 时查当前聊天最近几轮，默认 10"},
    }})

    async def call(self, context, path="", start_line=1, lines=80, section="", part="",
                   request_msg_id="", hours=6, limit=10):
        if not self.active:
            return "架构读取工具已关闭。"
        chat = runtime.chat_of(context)
        public_files = sources()
        if section in ("persona", "prompts", "env", "logs", "turns"):
            if not is_admin_request(chat, request_msg_id):
                return "只有管理员本人这一轮当面要求时，才可只读查看人设、提示词原文、运行环境配置、日志或轮次记录。"
            if section == "persona":
                text, src, matches = await _read_persona()
                sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                return json.dumps({"source": src, "sha256": sha, "matches_repo_file": matches,
                                   **_paginate(text, start_line, lines)}, ensure_ascii=False)
            if section == "prompts":
                parts, src, matches = await _prompt_parts()
                chosen = (part or "summary").strip().lower()
                if chosen == "summary":
                    return json.dumps({
                        "persona_source": src,
                        "matches_repo_file": matches,
                        "sections": {k: {"lines": len(v.splitlines()), "chars": len(v)} for k, v in parts.items() if k != "all"},
                        "persona": parts["persona"],
                        "tip": "如需具体某个规则段的全文或当前轮完整系统提示词，请传 part 名称并用 start_line 分页读取。",
                    }, ensure_ascii=False)
                if chosen not in parts:
                    return f"没有这个提示词分段，可选：{', '.join(parts)}。"
                return json.dumps({"part": chosen, **_paginate(parts[chosen], start_line, lines)}, ensure_ascii=False)
            if section == "env":
                return scrub_text(json.dumps(_read_env(chat), ensure_ascii=False))
            if section == "logs":
                return json.dumps(await _read_logs(hours), ensure_ascii=False)
            return json.dumps(_read_turns(chat, limit), ensure_ascii=False)

        if not path:
            from . import ALL
            return json.dumps({
                "architecture": "AstrBot宿主 + ling_core接管插件",
                "os": platform.system(),
                "current_chat_shadow": is_shadow(chat, runtime.cfg),
                "active_tools": [tool.name for tool in ALL if tool.active],
                "host_tools": runtime.cfg.get("host_tools", []),
                "python_sandbox_enabled": runtime.cfg.get("sandbox", {}).get("enabled", False),
                "files": sorted(public_files),
                "admin_only_sections": ["persona", "prompts", "env", "logs", "turns"],
                "start_here": "assets/architecture.md",
            }, ensure_ascii=False)

        is_admin = is_admin_request(chat, request_msg_id)
        allowed = admin_sources() if is_admin else public_files
        if path not in allowed:
            if path in admin_sources():
                return "该路径不在公开架构可读清单中，只有管理员本人当面要求时才可只读查看。"
            return "该路径不在自身架构可读清单中。只可读插件源码与架构说明。"
        data = allowed[path].read_bytes()
        text = scrub_text(data.decode("utf8"))
        return json.dumps({"path": path, "sha256": hashlib.sha256(data).hexdigest(),
                           **_paginate(text, start_line, lines, limit_lines=120)}, ensure_ascii=False)
