"""Runs inside task containers. Nothing under /work is trusted, so reads are bounded, regular files only and never follow links.
No argument gives the full report, status gives progress and output so far, snapshot records what is installed."""
import base64
import json
import os
import re
import site
import stat
import sys
from pathlib import Path

IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
TEXTS = {".txt", ".csv", ".json", ".md", ".py"}
STATE = "/work/.job"
OUTPUT = Path("/work/output")
NPM_GLOBAL = ("/usr/local/lib/node_modules", "/usr/lib/node_modules")


def open_regular(path):
    """普通文件的读取句柄。链接、管道、目录和不存在的路径都给 None。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    if stat.S_ISREG(os.fstat(fd).st_mode):
        return os.fdopen(fd, "rb")
    os.close(fd)
    return None


def read_end(path, limit):
    source = open_regular(path)
    if source is None:
        return b""
    with source:
        source.seek(max(0, os.fstat(source.fileno()).st_size - limit))
        return source.read(limit)


def load(path, limit):
    """任务可能改写过的 JSON 文件，不是对象就当没有。"""
    try:
        value = json.loads(read_end(path, limit))
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def output_tail(limit):
    return read_end(f"{STATE}/output.log", limit).decode("utf8", "replace")


def artifacts():
    """选文件的规则和上限同快沙箱的 exporter.py，返回结构也相同。"""
    out = []
    total = 0
    if OUTPUT.is_symlink() or not OUTPUT.is_dir():
        return out
    for path in sorted(OUTPUT.iterdir()):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", path.name):
            continue
        suffix = path.suffix.lower()
        if suffix not in IMAGES | TEXTS:
            continue
        limit = (8 if suffix in IMAGES else 2) * 1024 * 1024  # 长图、动图单张 8MB
        source = open_regular(path)
        if source is None:
            continue
        with source:
            if os.fstat(source.fileno()).st_size > limit:
                continue
            data = source.read(limit + 1)
        if len(data) > limit:
            continue
        total += len(data)
        if total > 16 * 1024 * 1024 or len(out) >= 6:
            break
        out.append({"name": path.name, "data": base64.b64encode(data).decode()})
    return out


def packages(npm_roots=NPM_GLOBAL):
    """这个容器根目录里装着的包。"""
    stems = (info.name.removesuffix(".dist-info").rpartition("-") for folder in site.getsitepackages() for info in Path(folder).glob("*.dist-info"))
    pip = {f"{name}=={version}" for name, _, version in stems}
    dpkg = read_end("/var/lib/dpkg/status", 32 * 1024 * 1024).decode("utf8", "replace")
    rows = (dict(re.findall(r"^(Package|Status|Version): (.+)$", block, re.M)) for block in dpkg.split("\n\n"))
    apt = {f"{row['Package']}={row['Version']}" for row in rows if len(row) == 3 and row["Status"] == "install ok installed"}
    npm = set()
    for root in npm_roots:
        for manifest in [*Path(root).glob("*/package.json"), *Path(root).glob("@*/*/package.json")]:
            info = load(manifest, 1024 * 1024)
            if "name" in info and "version" in info:
                npm.add(f"{info['name']}@{info['version']}")
    return {"pip": pip, "apt": apt, "npm": npm}


def snapshot():
    """看护进程定期在任务容器里跑。npm 不带 -g 时默认装进工作目录，所以多看一处。"""
    now = packages((*NPM_GLOBAL, "/work/node_modules"))
    Path(f"{STATE}/packages.json.new").write_text(json.dumps({kind: sorted(names) for kind, names in now.items()}))
    os.replace(f"{STATE}/packages.json.new", f"{STATE}/packages.json")


def installed():
    """一次性容器的根目录就是干净的镜像，用它当基线，和任务容器记下的清单比。"""
    now = load(f"{STATE}/packages.json", 8 * 1024 * 1024)
    result = {}
    for kind, base in packages().items():
        names = now.get(kind)
        fresh = {name[:120] for name in names if isinstance(name, str)} - base if isinstance(names, list) else set()
        result[kind] = sorted(fresh)[:300]
    return result


def status():
    progress = read_end("/work/progress.txt", 1200).decode("utf8", "replace").strip()
    return {"exit": load(f"{STATE}/exit.json", 4096), "progress": progress[-300:], "tail": output_tail(4096)}


def collect():
    usage = os.statvfs("/work")
    return {"artifacts": artifacts(), "tail": output_tail(8192), "exit": load(f"{STATE}/exit.json", 4096),
            "disk_mb": (usage.f_blocks - usage.f_bfree) * usage.f_frsize // (1024 * 1024), "installed": installed()}


if __name__ == "__main__":
    if sys.argv[1:] == ["snapshot"]:
        snapshot()
    else:
        print(json.dumps(status() if sys.argv[1:] == ["status"] else collect()))
