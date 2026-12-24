"""认得的形象：参考图与群友记图共用向量库，只把认出的名字写回聊天。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path

import aiohttp
import numpy as np
from PIL import Image

# 10-20 Qwen3-VL 实测：三张 DeepSeek/GPT/Claude 梗图对正确角色 0.77–0.81，其他最高 0.71；
# 其余 855 张图 p99 为 0.732，超过 0.74 的都是真的大肥鱼图。
MATCH_THRESHOLD = 0.74
MARGIN = 0.05
ASSETS = Path(__file__).resolve().parents[1] / "assets"
IMAGE_TAG = re.compile(r"\[图片(?:未读取)?(?:：[^\]]*)?\]")
VARIANT = re.compile(r"\s*[（(【\[][^（）()【】\[\]]*[）)】\]]\s*$")
REAL_PERSON = re.compile(
    r"真人|自拍|实拍|生活照|证件照|人像照|写真|coser|cosplay|角色扮演者|模特|明星|"
    r"照片(?:中|里)的?(?:一位|一名|一个)?(?:男|女|人)|(?:一位|一名)(?:年轻)?(?:男|女)(?:子|性|士|生)", re.I)


def base_name(name: str) -> str:
    text = name.strip()
    while stripped := VARIANT.sub("", text).strip():
        if stripped == text:
            break
        text = stripped
    return text


def judge(scores: list[tuple[str, float]]) -> str:
    best = {}
    for label, score in scores:
        key = base_name(label).casefold()
        if key not in best or score > best[key][1]:
            best[key] = (label, score)
    ranked = sorted(best.values(), key=lambda item: -item[1])
    if not ranked:
        return ""
    label, score = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0
    return label if score >= MATCH_THRESHOLD and score >= second + MARGIN else ""


async def embed(path: str) -> np.ndarray:
    from .. import images, runtime

    cfg = runtime.cfg["image_memory"]
    provider = runtime.context.get_provider_by_id(cfg["provider_id"]).provider_config
    small = Path(images.for_llm(path))
    with Image.open(small) as image:
        mime = Image.MIME[image.format]
    uri = f"data:{mime};base64," + base64.b64encode(small.read_bytes()).decode("ascii")
    base = provider["embedding_api_base"].rstrip("/").removesuffix("/embeddings")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as http:
        async with http.post(base + "/embeddings", headers={"Authorization": "Bearer " + provider["embedding_api_key"]},
                             json={"model": cfg["model"], "input": {"image": uri}}) as response:
            response.raise_for_status()
            vec = np.asarray((await response.json())["data"][0]["embedding"], dtype=np.float32)
    return vec / np.linalg.norm(vec)


def references() -> list[tuple[str, str, str]]:
    from .. import runtime

    gallery = runtime.data_dir / "gallery"
    characters = json.loads((ASSETS / "ai_chan.json").read_text("utf-8"))["characters"]
    photos = json.loads((ASSETS / "gallery.json").read_text("utf-8"))["photos"]
    refs = [(str(gallery / s["file"]), c["name"], "ai_chan_ref") for c in characters for s in c["sheets"]]
    refs.extend((str(gallery / p["file"]), "翎", "ling_self_ref") for p in photos
                if (p["kind"] == "reference" and p["reference_kind"] in ("identity", "expression")) or p["kind"] == "selfie")
    return refs


class ImageMemory:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS refs (hash TEXT, path TEXT, label TEXT, source TEXT,
                user_id TEXT, added REAL, emb BLOB, PRIMARY KEY(hash, label));
            CREATE TABLE IF NOT EXISTS matches (hash TEXT PRIMARY KEY, label TEXT);
            CREATE TABLE IF NOT EXISTS marks (key TEXT PRIMARY KEY, value TEXT);
        ''')
        self.lock = asyncio.Lock()
        self.ready = False

    def add(self, path: str, label: str, source: str, user_id: str = "", vec=None, added=None) -> bool:
        hash = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        label = base_name(label)
        row = self.db.execute("SELECT emb FROM refs WHERE hash=? AND emb IS NOT NULL", (hash,)).fetchone()
        emb = np.asarray(vec, dtype=np.float32).tobytes() if vec is not None else row[0] if row else None
        with self.db:
            cur = self.db.execute("INSERT OR IGNORE INTO refs VALUES (?,?,?,?,?,?,?)",
                                  (hash, str(path), label, source, user_id, time.time() if added is None else added, emb))
            filled = self.db.execute("UPDATE refs SET emb=? WHERE hash=? AND emb IS NULL", (emb, hash)).rowcount if emb is not None else 0
            if cur.rowcount or filled:
                self.db.execute("DELETE FROM matches")
        return bool(cur.rowcount)

    def labels(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT DISTINCT label FROM refs WHERE source='member' ORDER BY label")]

    def forget(self, label: str) -> int:
        names = [n for n in self.labels() if base_name(n).casefold() == base_name(label).casefold()]
        with self.db:
            count = 0
            for name in names:
                count += self.db.execute("DELETE FROM refs WHERE source='member' AND label=?", (name,)).rowcount
            if count:
                self.db.execute("DELETE FROM matches")
        return count

    async def prepare(self):
        from .. import runtime

        if not runtime.cfg["image_memory"]["provider_id"]:
            return
        async with self.lock:
            self.ready = False
            space = json.dumps([runtime.cfg["image_memory"][k] for k in ("provider_id", "model")])
            previous = self.db.execute("SELECT value FROM marks WHERE key='embedding'").fetchone()
            if previous and previous[0] != space:
                with self.db:
                    self.db.execute("UPDATE refs SET emb=NULL")
                    self.db.execute("DELETE FROM matches")
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO marks VALUES ('embedding',?)", (space,))
            refs = references()
            # 缺文件时不记完成签名，图库同步后重启仍会补齐。
            existing = [(p, n, s, hashlib.sha256(Path(p).read_bytes()).hexdigest()) for p, n, s in refs if Path(p).is_file()]
            signature = json.dumps(existing, ensure_ascii=False)
            row = self.db.execute("SELECT value FROM marks WHERE key='refs'").fetchone()
            if not row or row[0] != signature:
                for path, label, source, _ in existing:
                    self.add(path, label, source)
                keep = {(h, base_name(n)) for _, n, _, h in existing}
                with self.db:
                    for hash, label in self.db.execute("SELECT hash,label FROM refs WHERE source!='member'").fetchall():
                        if (hash, label) not in keep:
                            self.db.execute("DELETE FROM refs WHERE hash=? AND label=?", (hash, label))
                    self.db.execute("DELETE FROM matches")
            for hash, path in self.db.execute("SELECT hash,path FROM refs WHERE emb IS NULL GROUP BY hash").fetchall():
                vec = await embed(path)
                with self.db:
                    self.db.execute("UPDATE refs SET emb=? WHERE hash=?", (vec.tobytes(), hash))
                    self.db.execute("DELETE FROM matches")
            if len(existing) == len(refs):
                with self.db:
                    self.db.execute("INSERT OR REPLACE INTO marks VALUES ('refs',?)", (signature,))
                self.ready = True

    async def recognize(self, path: str) -> str:
        from .. import runtime

        if not runtime.cfg["image_memory"]["provider_id"]:
            return ""
        hash = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        async with self.lock:
            if not self.ready:
                return ""
            cached = self.db.execute("SELECT label FROM matches WHERE hash=?", (hash,)).fetchone()
            if cached is not None:
                return cached[0]
            rows = self.db.execute("SELECT label,emb FROM refs WHERE emb IS NOT NULL").fetchall()
            if not rows or self.db.execute("SELECT 1 FROM refs WHERE emb IS NULL LIMIT 1").fetchone():
                return ""  # 参考向量没就绪不缓存，避免旧版 @翎 时抢跑后一直认不出的坑。
            vec = await embed(path)
            label = judge([(n, float(np.frombuffer(e, dtype=np.float32) @ vec)) for n, e in rows])
            with self.db:
                self.db.execute("INSERT INTO matches VALUES (?,?)", (hash, label))
            return label

    async def annotate(self, msg, excluded: list[int]):
        from .. import runtime
        from astrbot.core import logger

        labels = []
        for i, path in enumerate(msg.images):
            try:
                labels.append(await self.recognize(path) if path and i not in excluded else "")
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                logger.warning(f"[ling_core] 图片 #{i+1} 比对失败，保留原描述：{type(exc).__name__}")
                labels.append("")
        tags = iter(labels)
        def replace(match):
            label = next(tags, "")
            tag = match[0]
            return tag[:-1] + ("。" if tag != "[图片]" else "：") + f"认得：{label}]" if label else tag
        msg.text = IMAGE_TAG.sub(replace, msg.text)
        runtime.transcript.save(msg)
