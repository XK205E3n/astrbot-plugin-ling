"""PID 1 of a task container. Runs /work/job.py, keeps the end of its output and records how it ended."""
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path

STATE = Path("/work/.job")
RESERVE_BYTES = 1024 * 1024
KEEP = 256 * 1024
LIMIT_SECONDS = 1500
SNAPSHOT_SECONDS = 30
requested = False


def kill_everyone():
    # PID 1 的 kill(-1) 打到容器里除自己外的所有进程，setsid 逃出进程组的也跑不掉
    try:
        os.kill(-1, signal.SIGKILL)
    except ProcessLookupError:
        pass


def on_stop(signum, frame):
    global requested
    requested = True
    kill_everyone()


def publish(name, data):
    """整个换掉状态文件，读的一方不会看到写了一半的内容。"""
    temporary = STATE / (name + ".new")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, STATE / name)
    except OSError:  # 盘写满时这一轮写不进去，内存里还有，下一轮再写
        pass


def snapshot():
    # 新装的包在容器的根目录里，只有容器自己看得到，定期记到 /work，容器被内存杀掉也留得下
    try:
        subprocess.run([sys.executable, "-I", "/opt/job_collect.py", "snapshot"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def job_exit(pid):
    """收掉所有已死的子进程，孤儿也归 PID 1 管，不收会占满 pids 上限。返回任务本身的退出码。"""
    code = None
    while True:
        try:
            dead, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return code
        if dead == 0:
            return code
        if dead == pid:
            code = os.waitstatus_to_exitcode(status)


def main():
    if os.getpid() != 1:  # 容器外跑 kill(-1) 会杀光这个用户的所有进程
        raise SystemExit("job_supervisor only runs as PID 1 of a task container")
    STATE.mkdir(exist_ok=True)
    # 任务把盘写满时靠这块预留空间写下日志和退出码
    (STATE / "reserve").write_bytes(bytes(RESERVE_BYTES))
    signal.signal(signal.SIGUSR1, on_stop)
    began = time.monotonic()
    job = subprocess.Popen([sys.executable, "-u", "/work/job.py"], cwd="/work", stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    selector = selectors.DefaultSelector()
    selector.register(job.stdout, selectors.EVENT_READ)
    tail = bytearray()
    code, killed, dirty = None, False, False
    flushed = snapped = began
    while code is None or selector.get_map():
        for key, _ in selector.select(1):
            piece = os.read(key.fd, 65536)
            if not piece:
                selector.unregister(key.fileobj)
                continue
            tail += piece
            del tail[:-KEEP]
            dirty = True
        now = time.monotonic()
        if code is None:  # 先定 killed 再收子进程，SIGUSR1 当场就杀，等收完再看就成了自己结束
            killed = requested or now - began >= LIMIT_SECONDS
            code = job_exit(job.pid)
        if killed or code is not None:  # 主程序结束后留下的后台进程也清掉，否则管道一直不关
            kill_everyone()
        if dirty and now - flushed >= 1:
            publish("output.log", bytes(tail))
            flushed, dirty = now, False
        if now - snapped >= SNAPSHOT_SECONDS:
            snapshot()
            snapped = now
    (STATE / "reserve").unlink(missing_ok=True)
    publish("output.log", bytes(tail))
    snapshot()
    publish("exit.json", json.dumps({"exit_code": code, "killed": killed, "seconds": int(time.monotonic() - began)}).encode())
    while True:
        signal.pause()


if __name__ == "__main__":
    main()
