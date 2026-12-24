"""Public-only downloads and bounded per-chat sandbox artifacts."""
import asyncio
import base64
import ipaddress
import json
import re
import socket
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp
from PIL import Image

from .github_mirror import MIRRORS, is_github, mirrored, original_url

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
MAX_INPUT = 32 * 1024 * 1024


def public_ip(value):
    address = ipaddress.ip_address(value)
    if not address.is_global or address.is_multicast:
        raise ValueError("只下载公网文件，不能访问本机、私网或元数据地址")
    return value


def public_url(url, any_port=False):
    p = urlsplit(url)
    if p.scheme not in {"http", "https"} or not p.hostname or p.username is not None or p.password is not None:
        raise ValueError("下载地址必须是无登录信息的 HTTP(S) 链接")
    if not any_port and p.port not in (None, 80, 443):
        raise ValueError("只开放公网 HTTP/HTTPS 标准端口")
    try:
        address = ipaddress.ip_address(p.hostname)
    except ValueError:
        return url
    public_ip(str(address))
    return url


class PublicResolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        rows = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM, family=family)
        # Return only checked numeric addresses to aiohttp; it must not resolve a second time.
        return [dict(hostname=host, host=public_ip(addr[0]), port=port, family=fam, proto=proto, flags=0)
                for fam, _, proto, _, addr in rows]

    async def close(self):
        pass


async def _download(url, limit, mirror, any_port=False):
    connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
    async with aiohttp.ClientSession(connector=connector, trust_env=False, auto_decompress=False,
                                     headers={"Accept-Encoding": "identity"},
                                     timeout=aiohttp.ClientTimeout(total=20)) as session:
        for _ in range(4):
            public_url(url, any_port)
            url = public_url(mirrored(url, mirror), any_port)
            async with session.get(url, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308):
                    url = urljoin(url, response.headers["Location"])
                    continue
                response.raise_for_status()
                if response.content_length is not None and response.content_length > limit:
                    raise ValueError("下载文件超过沙箱输入上限")
                data = bytearray()
                async for block in response.content.iter_chunked(65536):
                    data.extend(block)
                    if len(data) > limit:
                        raise ValueError("下载文件超过沙箱输入上限")
                return bytes(data)
    raise ValueError("下载重定向次数过多")


async def download(url, limit, mirrors=MIRRORS):
    # Retry a GitHub object only through configured mirrors, never at its original host.
    url = original_url(url, mirrors)
    candidates = mirrors if is_github(url) else ((mirrors[0] if mirrors else ""),)
    if not candidates:
        raise ValueError("GitHub下载镜像未配置")
    for index, mirror in enumerate(candidates):
        try:
            return await _download(url, limit, mirror)
        except (aiohttp.ClientError, TimeoutError):
            if index == len(candidates) - 1:
                raise


def mirrors_of(runtime):
    return tuple(runtime.cfg.get("sandbox", {}).get("github_mirrors", MIRRORS))


async def chat_image(runtime, chat, spec, limit):
    """当前聊天里一条消息的第 n 张图（先直接图片，再转发图片），只读本聊天的图片缓存或公网链接。"""
    mid, _, nth = spec.partition("#")
    message = runtime.transcript.find(chat, mid)
    if message is None:
        raise ValueError("图片消息不在当前聊天记录中")
    pictures = [*message.images, *message.forward_images]
    index = int(nth or 1) - 1
    if index < 0 or index >= len(pictures) or not pictures[index]:
        raise ValueError("这条消息的指定图片未缓存成功")
    source = pictures[index]
    if source.startswith(("http://", "https://")):
        return await download(source, limit, mirrors_of(runtime))
    path = Path(source).resolve()
    if not path.is_relative_to((runtime.data_dir / "images").resolve()) or not path.is_file():
        raise ValueError("只允许导入当前聊天的图片缓存")
    with path.open("rb") as image:
        content = image.read(limit + 1)
    if len(content) > limit:
        raise ValueError("图片超过沙箱输入上限")
    return content


async def chat_file(runtime, chat, message, limit):
    """一条文件消息里的文件。官方附件地址会过期，收到时已存到本地；没存上的（太大或当时没下到）按原地址再试一次。"""
    file = message.files[0]
    if file["id"].startswith(("http://", "https://")):
        return await _download(file["id"], limit, "", any_port=True)
    path = Path(file["id"]).resolve()
    if not path.is_relative_to((runtime.data_dir / "files").resolve()) or not path.is_file():
        raise ValueError(f"文件「{file['name']}」的本地缓存没有了，请对方重发")
    with path.open("rb") as source:
        content = source.read(limit + 1)
    if len(content) > limit:
        raise ValueError("文件超过沙箱输入上限")
    return content


def file_input_name(name, n):
    """原名能当文件名就用原名，否则 file_n 加原后缀。"""
    if NAME.fullmatch(name):
        return name
    suffix = Path(name).suffix
    return f"file_{n}" + (suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", suffix) else "")


async def inputs(runtime, chat, files, msg_id, limit):
    if len(files) > 3:
        raise ValueError("一次最多下载3个文件")
    names = [f["name"] for f in files]
    if len(set(names)) != len(names) or any(not NAME.fullmatch(n) for n in names):
        raise ValueError("输入文件名须唯一且不能带目录")
    values = await asyncio.gather(*(download(f["url"], limit, mirrors_of(runtime)) for f in files))
    data = dict(zip(names, values))
    specs = [s.strip() for s in msg_id.split(",") if s.strip()]
    if len(specs) > 3:
        raise ValueError("一次最多读3个聊天图片或文件")
    counts = {"image": 0, "file": 0}
    for spec in specs:
        message = runtime.transcript.find(chat, spec.partition("#")[0])
        kind = "file" if message is not None and message.files else "image"   # QQ 的文件消息只有一个文件，不带图
        counts[kind] += 1
        if kind == "file":
            name = file_input_name(message.files[0]["name"], counts["file"])
            content = await chat_file(runtime, chat, message, limit)
        else:
            name = f"image_{counts['image']}"
            content = await chat_image(runtime, chat, spec, limit)
        if name in data:
            raise ValueError(f"输入文件重名：{name}")
        data[name] = content
    if sum(map(len, data.values())) > MAX_INPUT:
        raise ValueError("本轮输入合计超过32MB")
    return {name: base64.b64encode(value).decode() for name, value in data.items()}


IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
TEXTS = {".txt", ".csv", ".json", ".md", ".py"}


def save_outputs(root, chat, run_id, artifacts):
    """产出按顺序编号 sandbox:<run>_<n>：图片能发，文本给她看前 4000 字；两种都能用存档工具存进存档区。"""
    folder = root / run_id
    folder.mkdir(parents=True, exist_ok=False)
    saved = []
    total = 0
    for item in artifacts[:6]:
        name = item["name"]
        suffix = Path(name).suffix.lower()
        if not NAME.fullmatch(name) or suffix not in IMAGES | TEXTS:
            continue
        data = base64.b64decode(item["data"], validate=True)
        total += len(data)
        if len(data) > (8 if suffix in IMAGES else 2) * 1024 * 1024 or total > 16 * 1024 * 1024:
            raise ValueError("沙箱输出文件过大")
        ref = f"sandbox:{run_id}_{len(saved)}"
        path = folder / f"{len(saved)}{suffix}"
        path.write_bytes(data)
        if suffix in TEXTS:
            text = data.decode("utf8", "replace")
            saved.append({"name": name, "path": path.name, "ref": ref, "text": text[:4000], "truncated": len(text) > 4000})
            continue
        try:
            with Image.open(path) as image:
                # 长图（连环画拼接）放宽到 4000 万像素；只有 GIF 可以多帧。
                if (image.format not in {"PNG", "JPEG", "WEBP", "GIF"} or image.width * image.height > 40_000_000
                        or (image.format != "GIF" and getattr(image, "n_frames", 1) != 1)):
                    raise ValueError("unsupported image size or format")
                image.verify()
        except (OSError, ValueError, Image.DecompressionBombError):
            path.unlink()
            saved.append({"name": name, "error": "输出图片无效或过大"})
            continue
        saved.append({"name": name, "path": path.name, "ref": ref, "media": f"[图 {ref}]"})
    (folder / "result.json").write_text(json.dumps({"chat": chat, "files": saved}, ensure_ascii=False), "utf8")
    return [{k: v for k, v in item.items() if k != "path"} for item in saved]


def output_file(root, chat, ref):
    """sandbox:<run>_<n> → (产出文件路径, 原文件名)；只认本聊天的产出。"""
    match = re.fullmatch(r"([0-9a-f]{32})_([0-5])", ref)
    if not match:
        raise ValueError("沙箱产出编号不对，应为 sandbox:<run_id>_<n>")
    folder = root / match[1]
    try:
        result = json.loads((folder / "result.json").read_text("utf8"))
        item = result["files"][int(match[2])]
    except (OSError, ValueError, IndexError):
        raise ValueError("这个沙箱产出已过期或不存在（只留 24 小时）") from None
    if result["chat"] != chat or "path" not in item:
        raise ValueError("这个沙箱产出不属于当前聊天")
    return folder / item["path"], item["name"]


def prune(root):
    if not root.exists():
        return
    # These directories are created only by this host code, never mounted into containers.
    import shutil
    folders = []
    for folder in root.iterdir():
        if re.fullmatch(r"[0-9a-f]{32}", folder.name) and not folder.is_symlink() and folder.is_dir():
            size = sum(p.lstat().st_size for p in folder.iterdir())
            folders.append((folder.stat().st_mtime, folder, size))
    total = sum(size for _, _, size in folders)
    for stamp, folder, size in sorted(folders):
        if time.time() - stamp > 86400 or total > 512 * 1024 * 1024:
            shutil.rmtree(folder)
            total -= size
