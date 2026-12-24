#!/usr/bin/python3 -I
"""Root-owned fixed-argument gVisor launcher. No host paths or commands come from the job."""
import base64
import fcntl
import json
import os
import re
import resource
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

DOCKER = "/usr/bin/docker"
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "DOCKER_HOST": "unix:///var/run/docker.sock"}
MAX_REQUEST = 44 * 1024 * 1024
OUTPUT_LIMIT = 24 * 1024 * 1024  # 产出合计 16MB，base64 后约 21.4MB
ARCHIVE = "/var/lib/ling-sandbox/archive"
EMPTY = "/var/lib/ling-sandbox/empty"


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


def validate(job):
    if not isinstance(job, dict) or set(job) != {"code", "files", "timeout", "chat"} or not isinstance(job["code"], str) or len(job["code"].encode()) > 32768:
        raise ValueError("invalid code request")
    if not isinstance(job["chat"], str) or not re.fullmatch(r"[0-9a-f]{16}", job["chat"]):
        raise ValueError("invalid chat key")
    if type(job["timeout"]) is not int or not 1 <= job["timeout"] <= 60:
        raise ValueError("timeout must be 1..60 seconds")
    files = job["files"]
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
    """存档区由插件用户写入，这里只读挂进沙箱；目录不在、是链接或解析到存档区外，就挂一个空目录。"""
    path = os.path.join(ARCHIVE, sub)
    real = os.path.realpath(path)
    if os.path.islink(path) or not os.path.isdir(real) or not real.startswith(os.path.join(os.path.realpath(ARCHIVE), "")):
        return EMPTY
    return real


def run(job):
    validate(job)
    config = json.loads(Path("/etc/ling-sandbox.json").read_text())
    image = config["image"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("unverified sandbox image")
    name = "ling-sandbox-" + uuid.uuid4().hex
    started = time.monotonic()
    try:
        invoke(["run", "--detach", "--rm", "--pull=never", "--name", name,
                "--label", "ling.sandbox=true", "--runtime=ling-runsc",
                "--network=none", "--read-only", "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true", "--user=65534:65534",
                "--pids-limit=64", "--cpus=1", "--memory=768m", "--memory-swap=768m",
                "--ulimit", "nofile=256:256", "--ipc=private", "--log-driver=none",
                "--tmpfs", "/work:rw,nosuid,nodev,size=128m,uid=65534,gid=65534,mode=0700",
                "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=32m,mode=1777",
                "--mount", f"type=bind,source={archive('common')},target=/work/keep/common,readonly",
                "--mount", f"type=bind,source={archive('chats/' + job['chat'])},target=/work/keep/chat,readonly",
                "--env", "HOME=/work", "--env", "MPLCONFIGDIR=/tmp/mpl",
                "--env", "OPENBLAS_NUM_THREADS=1", "--env", "OMP_NUM_THREADS=1",
                "--workdir", "/work", image, "sleep", str(job["timeout"] + 20)], timeout=20)
        raw = invoke(["exec", "-i", name, "/usr/local/bin/python", "-I", "/opt/runner.py"],
                     data=json.dumps(job).encode(), timeout=job["timeout"] + 8)
        result = json.loads(raw)
        artifacts = json.loads(invoke(["exec", name, "/usr/local/bin/python", "-I", "/opt/exporter.py"], timeout=8))
        return {"runtime": "gvisor", "network": "none", "result": result,
                "artifacts": artifacts, "elapsed": round(time.monotonic() - started, 3)}
    finally:
        subprocess.run([DOCKER, "rm", "-f", name], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=10, env=ENV)


def main():
    if len(sys.argv) != 1:
        raise ValueError("no command-line arguments are accepted")
    data = sys.stdin.buffer.read(MAX_REQUEST + 1)
    if len(data) > MAX_REQUEST:
        raise ValueError("request too large")
    fd = os.open("/run/ling-sandbox.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"error": "sandbox_busy"}
        return run(json.loads(data))


if __name__ == "__main__":
    def cancel(signum, frame):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, cancel)
    try:
        response = main()
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        response = {"error": type(error).__name__, "detail": str(error)[:500]}
    print(json.dumps(response, ensure_ascii=False))
