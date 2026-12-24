#!/usr/bin/python3 -I
"""Root-owned fixed entry for task containers. A request only names a job, every path, image and command is fixed here."""
import base64
import contextlib
import fcntl
import grp
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

DOCKER = "/usr/bin/docker"
FALLOCATE = "/usr/bin/fallocate"
MKFS = "/usr/sbin/mkfs.ext4"
MOUNT = "/usr/bin/mount"
UMOUNT = "/usr/bin/umount"
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "DOCKER_HOST": "unix:///var/run/docker.sock"}
MAX_REQUEST = 44 * 1024 * 1024
OUTPUT_LIMIT = 24 * 1024 * 1024  # 产出合计 16MB，base64 后约 21.4MB
CONFIG = "/etc/ling-sandbox.json"
LOCK = "/run/ling-sandbox-job.lock"
ROOT = "/var/lib/ling-sandbox"
ARCHIVE = "/var/lib/ling-sandbox/archive"
EMPTY = "/var/lib/ling-sandbox/empty"
JOBS = "/var/lib/ling-sandbox/jobs"
TOKENS = "/run/ling-sandbox/job-tokens"
NET = "/var/lib/ling-sandbox/net"
PYTHON = "/usr/local/bin/python"
SUPERVISOR = "/opt/job_supervisor.py"
COLLECT = "/opt/job_collect.py"
NAME = "ling-job-"
MAX_JOBS = 5
MAX_CHAT_JOBS = 2
MIN_FREE = 8 * 1024 ** 3
DISK_BYTES = 2 * 1024 ** 3
STOP_AFTER = 1500
REMOVE_AFTER = 1800
FIELDS = {"start": {"action", "id", "chat", "code", "files", "token"}, "status": {"action", "id"},
          "stop": {"action", "id", "why"}, "collect": {"action", "id"}, "remove": {"action", "id"}, "list": {"action"}}
# apt 和 dpkg 要改属主、切用户，pip 不另要能力。KILL 给 PID 1，否则杀不掉切了用户的进程。
CAPS = ["--cap-add=CHOWN", "--cap-add=DAC_OVERRIDE", "--cap-add=FOWNER", "--cap-add=SETUID", "--cap-add=SETGID", "--cap-add=KILL"]


def invoke(args, *, data=None, timeout=15):
    with tempfile.TemporaryFile(dir="/run") as output:
        def limit():
            resource.setrlimit(resource.RLIMIT_FSIZE, (OUTPUT_LIMIT, OUTPUT_LIMIT))
        completed = subprocess.run([DOCKER, *args], input=data, stdout=output, stderr=subprocess.STDOUT,
                                   timeout=timeout, env=ENV, preexec_fn=limit)
        output.seek(0)
        result = output.read(OUTPUT_LIMIT + 1)
    if completed.returncode or len(result) > OUTPUT_LIMIT:
        raise RuntimeError("container command failed: " + result[:350].decode("utf8", "replace"))
    return result


def host(*args):
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, env=ENV)


@contextlib.contextmanager
def locked():
    """start、stop、remove 和 reap 互相排队，上限检查和建盘之间不能插进别的改动。"""
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def is_hex(value, size):
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{size}}}", value) is not None


def validate(req):
    if not isinstance(req, dict) or not isinstance(req.get("action"), str) or set(req) != FIELDS.get(req["action"]):
        raise ValueError("invalid request")
    if req["action"] != "list" and not is_hex(req["id"], 32):
        raise ValueError("invalid job id")
    if req["action"] == "stop" and req["why"] not in ("cancel", "timeout"):
        raise ValueError("invalid stop reason")
    if req["action"] != "start":
        return
    if not is_hex(req["chat"], 16) or not is_hex(req["token"], 32):
        raise ValueError("invalid chat or token")
    if not isinstance(req["code"], str) or len(req["code"].encode()) > 65536:
        raise ValueError("invalid code")
    files = req["files"]
    if not isinstance(files, dict) or len(files) > 6:
        raise ValueError("too many inputs")
    total = 0
    for name, value in files.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", name) or not isinstance(value, str):
            raise ValueError("invalid input name")
        total += len(base64.b64decode(value, validate=True))
    if total > 32 * 1024 * 1024:
        raise ValueError("input data too large")


def archive(sub):
    """存档区由插件用户写入，这里只读挂进沙箱。目录不在、是链接或解析到存档区外，就挂一个空目录。"""
    path = os.path.join(ARCHIVE, sub)
    real = os.path.realpath(path)
    if os.path.islink(path) or not os.path.isdir(real) or not real.startswith(os.path.join(os.path.realpath(ARCHIVE), "")):
        return EMPTY
    return real


def settings():
    config = json.loads(Path(CONFIG).read_text())
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", config["job_image"]):
        raise ValueError("unverified job image")
    return config


def work(job_id):
    return os.path.join(JOBS, job_id, "work")


def marked(job_id):
    """stop 留在宿主这边的记号，容器够不到。"""
    return os.path.exists(os.path.join(JOBS, job_id, "stopped"))


def containers():
    rows = invoke(["ps", "-a", "--filter", "label=ling.job=true", "--format",
                   '{{.Names}} {{.Label "ling.job.chat"}} {{.Label "ling.job.started"}} {{.State}}'])
    jobs = []
    for name, chat, started, state in (row.split() for row in rows.decode().splitlines()):
        job_id = name.removeprefix(NAME)
        if is_hex(job_id, 32):
            jobs.append({"id": job_id, "chat": chat, "started": int(started), "running": state == "running"})
    return jobs


def inspect(job_id):
    try:
        return json.loads(invoke(["container", "inspect", NAME + job_id]))[0]
    except RuntimeError as error:
        if "No such container" in str(error):
            return None
        raise


def last_json(raw):
    # docker run 的告警和结果混在同一个输出里，结果总是最后一行
    return json.loads(raw.strip().rpartition(b"\n")[2])


def disposable(job_id, *args, timeout=30):
    """用断网、只读根、只读 /work 的一次性容器读任务的盘，任务容器死了也能读。"""
    config = settings()
    name = "ling-job-read-" + uuid.uuid4().hex
    try:
        return invoke(["run", "--rm", "--pull=never", "--name", name, f"--runtime={config['job_runtime']}",
                       "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
                       "--user=0:0", "--pids-limit=64", "--cpus=1", "--memory=512m", "--memory-swap=512m",
                       "--cgroup-parent=ling-jobs.slice", "--log-driver=none",
                       "--mount", f"type=bind,source={work(job_id)},target=/work,readonly",
                       config["job_image"], PYTHON, "-I", COLLECT, *args], timeout=timeout)
    finally:
        subprocess.run([DOCKER, "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, env=ENV)


def peek(job_id, running):
    """任务留下的进度和记录。活着的容器里全是它的地盘，它弄坏自己时这里只是什么也读不到。"""
    try:
        raw = invoke(["exec", NAME + job_id, PYTHON, "-I", COLLECT, "status"], timeout=10) if running else disposable(job_id, "status")
        seen = last_json(raw)
    except (ValueError, RuntimeError, subprocess.SubprocessError):
        return {}
    return seen if isinstance(seen, dict) else {}


def exit_record(seen):
    """看护进程写的退出记录。任务能伪造这个文件，但只骗得了它自己。"""
    record = seen.get("exit")
    return record if isinstance(record, dict) and type(record.get("exit_code")) is int else None


def state_of(running, record, stopped):
    if record:
        return "stopped" if record.get("killed") else "finished"
    if stopped:
        return "stopped"
    return "running" if running else "finished"


def exit_code(record, info):
    if record:
        return record["exit_code"]
    return info["State"]["ExitCode"] if info and not info["State"]["Running"] else None


def oom_killed(info, record):
    """docker 的标记在隔离运行时下有时漏报（11-08 实测 1 次）。容器被 SIGKILL 而看护进程没留下记录，只可能是内存。"""
    state = info["State"]
    return state["OOMKilled"] or (not state["Running"] and record is None and state["ExitCode"] == 137)


def text(value, limit):
    return value.encode("utf8", "replace").decode()[-limit:] if isinstance(value, str) else ""


def status(job_id):
    info = inspect(job_id)
    if info is None:
        return {"state": "gone", "exit_code": None, "oom": False, "elapsed": 0, "progress": "", "tail": ""}
    running = info["State"]["Running"]
    seen = peek(job_id, running)
    record = exit_record(seen)
    seconds = record.get("seconds") if record else None
    return {"state": state_of(running, record, marked(job_id)), "exit_code": exit_code(record, info),
            "oom": oom_killed(info, record),
            "elapsed": seconds if type(seconds) is int else int(time.time()) - int(info["Config"]["Labels"]["ling.job.started"]),
            "progress": text(seen.get("progress"), 300), "tail": text(seen.get("tail"), 4096)}


def make_disk(job_id, code, files):
    """建 2GiB 的 /work。空间当场占满，几个任务加起来不会超卖宿主硬盘。此时盘是新的、容器还没跑，可以直接写。"""
    mount = work(job_id)
    image = os.path.join(JOBS, job_id, "disk.img")
    os.makedirs(mount, mode=0o700)
    host(FALLOCATE, "--length", str(DISK_BYTES), image)
    host(MKFS, "-q", "-F", "-m", "0", image)
    host(MOUNT, "-t", "ext4", "-o", "loop,nosuid,nodev", image, mount)
    Path(mount, "job.py").write_text(code, encoding="utf8")
    for sub in ("input", "output", "keep/common", "keep/chat"):
        Path(mount, sub).mkdir(parents=True)
    for name, value in files.items():
        Path(mount, "input", name).write_bytes(base64.b64decode(value, validate=True))


def grant_net(job_id, token, started):
    """代理凭这个文件认任务。先写临时名再换上，代理不会读到写了一半的。"""
    temporary = os.path.join(TOKENS, job_id + ".new")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o640)
    with os.fdopen(fd, "w") as out:
        os.fchown(out.fileno(), 0, grp.getgrnam("ling-net").gr_gid)
        json.dump({"token": token, "started": started}, out)
    os.replace(temporary, os.path.join(TOKENS, job_id + ".json"))


def revoke_net(job_id):
    """文件一没，代理两秒内断开这个任务还连着的连接。"""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(os.path.join(TOKENS, job_id + ".json"))


def net_summary(job_id):
    """代理记下的上网统计。站点名是任务自己填的，只留访问最多的一些。"""
    try:
        fd = os.open(os.path.join(NET, job_id + ".json"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            seen = json.loads(source.read(1024 * 1024))
        sites = sorted(seen["sites"].items(), key=lambda site: -site[1])[:20]
        return {"requests": seen["requests"], "down_kb": seen["down"] // 1024, "up_kb": seen["up"] // 1024,
                "blocked": seen["blocked"], "sites": {name[:80]: count for name, count in sites}}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def drop_disk(job_id):
    """先卸载再删，卸载失败就停在这里，下一轮定时器再来。"""
    if not is_hex(job_id, 32):
        raise ValueError("invalid job id")
    revoke_net(job_id)
    if os.path.ismount(work(job_id)):
        host(UMOUNT, work(job_id))
    if os.path.exists(os.path.join(JOBS, job_id)):
        shutil.rmtree(os.path.join(JOBS, job_id))


def start(req):
    job_id, chat = req["id"], req["chat"]
    config = settings()
    jobs = containers()
    if any(job["id"] == job_id for job in jobs) or os.path.exists(os.path.join(JOBS, job_id)):
        return {"error": "exists", "detail": "这个任务编号已经用过"}
    if len(jobs) >= MAX_JOBS:
        return {"error": "busy", "detail": f"已有 {MAX_JOBS} 个任务"}
    if sum(job["chat"] == chat for job in jobs) >= MAX_CHAT_JOBS:
        return {"error": "chat_busy", "detail": f"这个聊天已有 {MAX_CHAT_JOBS} 个任务"}
    if shutil.disk_usage(ROOT).free < MIN_FREE:
        return {"error": "low_disk", "detail": "硬盘剩余不到 8GB"}
    started = int(time.time())
    proxy = config["job_proxy"].replace("://", f"://job:{req['token']}@", 1)
    proxies = [arg for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy") for arg in ("--env", f"{name}={proxy}")]
    proxies += [arg for name in ("NO_PROXY", "no_proxy") for arg in ("--env", f"{name}=localhost,127.0.0.1")]   # 克隆的项目常在本机起服务自测
    try:
        make_disk(job_id, req["code"], req["files"])
        grant_net(job_id, req["token"], started)
        invoke(["run", "--detach", "--pull=never", "--name", NAME + job_id,
                "--label", "ling.job=true", "--label", f"ling.job.chat={chat}", "--label", f"ling.job.started={started}",
                f"--runtime={config['job_runtime']}", f"--network={config['job_network']}",
                "--cap-drop=ALL", *CAPS, "--security-opt=no-new-privileges:true", "--user=0:0",
                "--pids-limit=256", "--cpus=1", "--memory=1536m", "--memory-swap=1536m",
                "--cgroup-parent=ling-jobs.slice", "--ipc=private", "--log-driver=none",
                "--mount", f"type=bind,source={work(job_id)},target=/work",
                "--mount", f"type=bind,source={archive('common')},target=/work/keep/common,readonly",
                "--mount", f"type=bind,source={archive('chats/' + chat)},target=/work/keep/chat,readonly",
                *proxies, "--workdir", "/work", config["job_image"], PYTHON, "-I", SUPERVISOR], timeout=30)
    except BaseException:
        remove_job(job_id)
        raise
    return {"ok": True, "started": started}


def stop_job(job_id, why):
    """代码自己结束后再 stop 只断网，state 仍是 finished。"""
    revoke_net(job_id)
    info = inspect(job_id)
    if info is None or not info["State"]["Running"]:
        return {"ok": True}
    invoke(["kill", "--signal=SIGUSR1", NAME + job_id])
    network = settings()["job_network"]
    if network in info["NetworkSettings"]["Networks"]:
        invoke(["network", "disconnect", "--force", network, NAME + job_id])
    Path(JOBS, job_id, "stopped").write_text(why)  # 两步都成功才留记号，失败时定时器下一轮再来
    return {"ok": True}


def remove_job(job_id):
    if inspect(job_id) is not None:
        invoke(["rm", "-f", NAME + job_id], timeout=30)
    drop_disk(job_id)
    return {"ok": True}


def collect(job_id):
    if not os.path.ismount(work(job_id)):
        return {"error": "gone", "detail": "临时盘已经没了"}
    info = inspect(job_id)
    seen = last_json(disposable(job_id, timeout=90))
    return {"tail": seen["tail"], "exit_code": exit_code(exit_record(seen), info), "oom": oom_killed(info, exit_record(seen)) if info else False,
            "artifacts": seen["artifacts"], "installed": seen["installed"], "net": net_summary(job_id), "disk_mb": seen["disk_mb"]}


def listing():
    now = int(time.time())
    return {"jobs": [{"id": job["id"], "chat": job["chat"], "age": now - job["started"],
                      "state": state_of(job["running"], exit_record(peek(job["id"], job["running"])), marked(job["id"]))}
                     for job in containers()]}


def reap():
    """定时器兜底。docker 查不到时整个跳过，不能把还有容器的盘当成没人要的。"""
    now = int(time.time())
    jobs = containers()
    known = {job["id"] for job in jobs}
    todo = []
    for job in jobs:
        age = now - job["started"]
        if age >= REMOVE_AFTER:
            todo.append(("removed", job["id"], remove_job, ()))
        elif age >= STOP_AFTER and job["running"] and not marked(job["id"]):
            todo.append(("stopped", job["id"], stop_job, ("timeout",)))
    todo += [("cleaned", path.name, drop_disk, ()) for path in Path(JOBS).iterdir() if is_hex(path.name, 32) and path.name not in known]
    report = {"stopped": [], "removed": [], "cleaned": [], "failed": []}
    for kind, job_id, action, extra in todo:
        try:
            action(job_id, *extra)
            report[kind].append(job_id)
        except (ValueError, OSError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
            report["failed"].append({"id": job_id, "detail": str(error)[:300]})
    return report


def main():
    if sys.argv[1:] == ["reap"]:
        with locked():
            return reap()
    if len(sys.argv) != 1:
        raise ValueError("only the reap argument is accepted")
    data = sys.stdin.buffer.read(MAX_REQUEST + 1)
    if len(data) > MAX_REQUEST:
        raise ValueError("request too large")
    req = json.loads(data)
    validate(req)
    action = req["action"]
    if action == "status":
        return status(req["id"])
    if action == "collect":
        return collect(req["id"])
    if action == "list":
        return listing()
    with locked():
        if action == "start":
            return start(req)
        return stop_job(req["id"], req["why"]) if action == "stop" else remove_job(req["id"])


def respond():
    try:
        return main()
    except (ValueError, OSError, RuntimeError, KeyError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        return {"error": type(error).__name__, "detail": str(error)[:500]}


if __name__ == "__main__":
    def cancel(signum, frame):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, cancel)
    print(json.dumps(respond()))
