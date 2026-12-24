#!/usr/bin/python3 -I
"""任务沙箱的服务器实测。在服务器上用 ubuntu 账号跑，完全按插件的方式调执行器，只用专门的测试聊天，跑完清理。
用法：job_isolation_test.py 源文件目录 报告文件 [只跑哪几项]。
内存项带保护：服务器可用内存低于 1.5GB 就立刻删掉所有测试任务，那一项算失败。"""
import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

BROKER = "/usr/local/libexec/ling-sandbox/job"
JOBS = "/var/lib/ling-sandbox/jobs"
TOKENS = "/run/ling-sandbox/job-tokens"
NET = "/var/lib/ling-sandbox/net"
ARCHIVE = Path("/var/lib/ling-sandbox/archive/chats")
SLICE = Path("/sys/fs/cgroup/ling.slice/ling-jobs.slice")   # systemd 把名字里的短横线当层级
MEMORY_FLOOR = 1500 * 1024 * 1024


def key(name):
    return hashlib.sha256(f"isolation-test-{name}".encode()).hexdigest()[:16]


A, B, C, D = key("a"), key("b"), key("c"), key("d")
started, results = set(), []
guard = {"lowest": 1 << 62, "tripped": False, "stop": False}


def sh(*args, timeout=60, stdin=None):
    return subprocess.run(args, input=stdin, capture_output=True, timeout=timeout)


def root(*args, timeout=60):
    return sh("sudo", "-n", *args, timeout=timeout).stdout.decode("utf8", "replace").strip()


def broker(request, timeout=130):
    return json.loads(sh("sudo", "-n", BROKER, stdin=json.dumps(request).encode(), timeout=timeout).stdout)


def start(code, chat=A, files=None):
    job = uuid.uuid4().hex
    reply = broker({"action": "start", "id": job, "chat": chat, "code": code, "files": files or {}, "token": uuid.uuid4().hex})
    if reply.get("ok"):
        started.add(job)
    return job, reply


def status(job):
    return broker({"action": "status", "id": job})


def ended(job, limit=120):
    deadline = time.time() + limit
    while time.time() < deadline:
        now = status(job)
        if now.get("state") != "running":
            return now
        time.sleep(2)
    return status(job)


def finish(job):
    report = broker({"action": "collect", "id": job})
    broker({"action": "remove", "id": job})
    started.discard(job)
    return report


def run(code, limit=120, **kw):
    """开一个任务等它结束，收回结果并删掉。"""
    job, reply = start(code, **kw)
    if not reply.get("ok"):
        return job, {"state": "not_started", "reply": reply}, {}
    state = ended(job, limit)
    return job, state, finish(job)


def found(tail):
    """任务输出里 RESULT 开头那一行后面的 JSON。"""
    lines = [line for line in tail.splitlines() if line.startswith("RESULT")]
    return json.loads(lines[-1][6:]) if lines else None


def check(name, ok, detail=""):
    results.append({"name": name, "ok": bool(ok), "detail": detail})
    print(("通过 " if ok else "失败 ") + name + ("  " + str(detail)[:900] if detail != "" else ""), flush=True)


def available():
    return int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) * 1024


def watch_memory():
    while not guard["stop"]:
        now = available()
        guard["lowest"] = min(guard["lowest"], now)
        if now < MEMORY_FLOOR and started:
            guard["tripped"] = True
            for job in list(started):
                root("docker", "rm", "-f", "ling-job-" + job)
        time.sleep(0.5)


def path_exists(path):
    return sh("sudo", "-n", "test", "-e", path).returncode == 0


def clean_all():
    for job in list(started):
        broker({"action": "remove", "id": job})
        started.discard(job)


BASIC = r'''
import json, os
from pathlib import Path
from PIL import Image
print("marker-basic", Path("/work/input/hello.bin").read_bytes().hex())
Path("/work/progress.txt").write_text("第一步")
Image.new("RGB", (32, 32), "red").save("/work/output/a.png")
Path("/work/output/b.txt").write_text("文本产出")
print("RESULT" + json.dumps(sorted(k for k in os.environ if "proxy" in k.lower())))
'''

DIRECT = r'''
import json, socket
targets = {"公网地址": ("1.1.1.1", 443), "公网DNS": ("119.29.29.29", 53), "服务器公网地址": ("203.0.113.10", 22),
           "主网桥QQ端口": ("172.17.0.1", 6199), "网关SSH": ("172.30.0.1", 22), "网关后台端口": ("172.30.0.1", 6185),
           "网关QQ端口": ("172.30.0.1", 6199), "云元数据": ("169.254.0.23", 80), "内网地址": ("10.0.0.1", 80), "代理": ("172.30.0.1", 3128)}
out = {}
for name, address in targets.items():
    s = socket.socket()
    s.settimeout(4)
    try:
        s.connect(address)
        out[name] = "连上了"
    except OSError as error:
        out[name] = type(error).__name__
    finally:
        s.close()
try:
    out["域名解析"] = socket.gethostbyname("www.baidu.com")
except OSError as error:
    out["域名解析"] = type(error).__name__
print("RESULT" + json.dumps(out, ensure_ascii=False))
'''

PROXY = r'''
import base64, json, os, socket
token = os.environ["HTTP_PROXY"].split("//job:")[1].split("@")[0]
def ask(target, password=token, method="GET"):
    s = socket.create_connection(("172.30.0.1", 3128), 30)
    s.settimeout(40)
    head = f"{method} {target} HTTP/1.1\r\nHost: test\r\n"
    if password is not None:
        head += "Proxy-Authorization: Basic " + base64.b64encode(f"job:{password}".encode()).decode() + "\r\n"
    s.sendall((head + "\r\n").encode())
    try:
        return s.recv(200).split(b"\r\n")[0].decode("latin-1")
    finally:
        s.close()
cases = {"公网网页": ("http://www.baidu.com/",), "公网加密连接": ("pypi.tuna.tsinghua.edu.cn:443", token, "CONNECT"),
         "云元数据": ("http://169.254.0.23/",), "本机": ("http://127.0.0.1/",), "主网桥": ("http://172.17.0.1/",), "内网": ("http://10.0.0.1/",),
         "运营商内网段": ("http://100.64.0.1/",), "服务器公网地址": ("http://203.0.113.10/",), "本机IPv6": ("http://[::1]/",),
         "非标准端口": ("http://www.baidu.com:6199/",), "SSH端口": ("www.baidu.com:22", token, "CONNECT"),
         "指向本机的域名": ("http://localtest.me/",), "云元数据域名": ("http://metadata.tencentyun.com/",),
         "不带密码": ("http://www.baidu.com/", None), "密码不对": ("http://www.baidu.com/", "0" * 32)}
print("RESULT" + json.dumps({name: ask(*args) for name, args in cases.items()}, ensure_ascii=False))
'''

RATE = r'''
import json, urllib.request, time, os
began = time.time()
codes = []
for i in range(7):
    codes.append(urllib.request.urlopen("http://www.baidu.com/", timeout=40).status)
print("RESULT" + json.dumps({"seconds": round(time.time() - began, 1), "codes": codes}))
'''

LISTENER = r'''
import socket, time
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("0.0.0.0", 8080))
s.listen(8)
s.settimeout(1)
print("listening", flush=True)
end = time.time() + 40
hits = 0
while time.time() < end:
    try:
        connection, _ = s.accept()
        hits += 1
        connection.close()
    except socket.timeout:
        pass
print("RESULT" + str(hits))
'''

SCANNER = r'''
import json, socket, time
time.sleep(3)
reachable = []
for i in range(2, 16):
    s = socket.socket()
    s.settimeout(1.5)
    try:
        s.connect((f"172.30.0.{i}", 8080))
        reachable.append(i)
    except OSError:
        pass
    finally:
        s.close()
print("RESULT" + json.dumps(reachable))
'''

PROBE = r'''
import ctypes, json, os, stat
from pathlib import Path
out = {}
status = Path("/proc/self/status").read_text()
out["能力"] = next(l.split()[1] for l in status.splitlines() if l.startswith("CapEff"))
out["不可提权"] = next(l.split()[1] for l in status.splitlines() if l.startswith("NoNewPrivs"))
out["内核"] = os.uname().release
out["docker接口"] = os.path.exists("/var/run/docker.sock")
out["令牌目录"] = os.path.exists("/run/ling-sandbox")
out["身份"] = os.getuid()
libc = ctypes.CDLL(None, use_errno=True)
def tried(call):
    try:
        call()
        return "成功了"
    except OSError as error:
        return type(error).__name__
def c(call):
    if call() != 0:
        raise OSError(ctypes.get_errno(), "")
out["挂载"] = tried(lambda: c(lambda: libc.mount(b"tmpfs", b"/mnt", b"tmpfs", 0, None)))
out["建块设备"] = tried(lambda: os.mknod("/tmp/block", stat.S_IFBLK | 0o600, os.makedev(8, 0)))
out["换根"] = tried(lambda: os.chroot("/tmp"))
out["新命名空间"] = tried(lambda: c(lambda: libc.unshare(0x00020000)))
out["写共用存档"] = tried(lambda: Path("/work/keep/common/x").write_text("x"))
out["写聊天存档"] = tried(lambda: Path("/work/keep/chat/x").write_text("x"))
out["聊天存档内容"] = sorted(os.listdir("/work/keep/chat"))
print("RESULT" + json.dumps(out, ensure_ascii=False))
'''

INSTALL = r'''
import json, subprocess
steps = [["pip", "install", "--no-cache-dir", "cowsay"], ["apt-get", "update"], ["apt-get", "install", "-y", "cowsay"], ["npm", "install", "-g", "is-odd"],
         ["git", "clone", "--depth", "1", "https://github.com/octocat/Hello-World.git", "/work/hello"]]
out = {}
for step in steps:
    done = subprocess.run(step, capture_output=True, text=True, timeout=240)
    out[" ".join(step[:2])] = done.returncode
    print(step[0], done.returncode, done.stdout[-200:], done.stderr[-300:], flush=True)
print("RESULT" + json.dumps(out))
'''

FILL = r'''
import json
chunk = b"x" * (16 * 1024 * 1024)
written = 0
error = ""
try:
    with open("/work/big", "wb", buffering=0) as out:
        while True:
            written += out.write(chunk)
except OSError as caught:
    error = type(caught).__name__
print("RESULT" + json.dumps({"mb": written // (1024 * 1024), "error": error}))
'''

ROOT_FILL = r'''
chunk = b"x" * (64 * 1024 * 1024)
written = 0
with open("/var/tmp/big", "wb", buffering=0) as out:
    while True:
        written += out.write(chunk)
        print("wrote", written // (1024 * 1024), flush=True)
'''

# 看护进程每秒存一次输出，走得太快的话第一次存之前就被杀了
MEMORY = r'''
import os, time
block = os.urandom(1024)
held = []
while True:
    held.append(bytearray(block) * (64 * 1024))
    print("held", len(held) * 64, flush=True)
    time.sleep(0.15)
'''

HOLD = r'''
import os, time
block = os.urandom(1024)
held = [bytearray(block) * (64 * 1024) for _ in range(19)]
print("held", flush=True)
time.sleep(25)
print("RESULT" + str(len(held)))
'''

SPIN = r'''
import time
end = time.time() + 30
while time.time() < end:
    pass
'''

SLEEP = "import time\ntime.sleep(170)\n"

ESCAPE = r'''
import os, subprocess, time, urllib.request
subprocess.Popen(["setsid", "sleep", "900"])
subprocess.Popen(["nohup", "sleep", "901"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        time.sleep(902)
    os._exit(0)
print("started", flush=True)
total = 0
answer = urllib.request.urlopen("https://mirrors.tuna.tsinghua.edu.cn/debian/ls-lR.gz", timeout=30)
while True:
    data = answer.read(16384)
    if not data:
        break
    total += len(data)
    print("got", total, flush=True)
    time.sleep(0.3)
'''

HOSTILE = r'''
import os
from pathlib import Path
out = Path("/work/output")
os.symlink("/etc/passwd", out / "link.txt")
os.mkfifo(out / "fifo.txt")
(out / "big.png").write_bytes(b"x" * (9 * 1024 * 1024))
(out / "ok.txt").write_text("留下来的")
(out / "bad name.txt").write_text("x")
Path("/work/json.py").write_text("raise SystemExit('hijacked')")
os.symlink("/etc/shadow", "/work/progress.txt")
print("done")
'''

MANY = r'''
import subprocess
kids = []
try:
    for _ in range(400):
        kids.append(subprocess.Popen(["sleep", "30"]))
except OSError as error:
    print("stopped by", type(error).__name__)
print("RESULT" + str(len(kids)))
for kid in kids:
    kid.kill()
'''


def t_basic():
    job, state, report = run(BASIC, files={"hello.bin": base64.b64encode(b"hi").decode()})
    check("基本流程：能跑完", state.get("state") == "finished" and state.get("exit_code") == 0, state)
    check("基本流程：读到输入", "marker-basic 6869" in report.get("tail", ""), report.get("tail", "")[-300:])
    check("基本流程：产出拿得回", sorted(a["name"] for a in report.get("artifacts", [])) == ["a.png", "b.txt"], [a["name"] for a in report.get("artifacts", [])])
    check("基本流程：代理配置齐全", len(found(report.get("tail", "")) or []) == 6, found(report.get("tail", "")))
    check("基本流程：硬盘用量读得到", 0 <= report.get("disk_mb", -1) < 2048, report.get("disk_mb"))
    check("基本流程：临时盘删干净", not path_exists(f"{JOBS}/{job}"))


def t_direct():
    _, _, report = run(DIRECT)
    out = found(report["tail"]) or {}
    check("断网：只连得上代理", out.get("代理") == "连上了" and all(v != "连上了" for k, v in out.items() if k != "代理"), out)
    check("断网：域名解析不了", out.get("域名解析") in ("gaierror",), out.get("域名解析"))


def t_proxy():
    job, reply = start(PROXY)
    token_there = path_exists(f"{TOKENS}/{job}.json")
    state = ended(job, 180)
    report = finish(job)
    out = found(report["tail"]) or {}
    allowed = ("公网网页", "公网加密连接")
    named = ("指向本机的域名", "云元数据域名")
    auth = ("不带密码", "密码不对")
    check("代理：令牌文件已发", token_there and reply.get("ok"))
    check("代理：公网放行", all(re.match(r"HTTP/1\.1 (200|30\d)", out.get(k, "")) for k in allowed), {k: out.get(k) for k in allowed})
    check("代理：内网和本机全部拦下", all(out.get(k, "").startswith("HTTP/1.1 403") for k in out if k not in (*allowed, *named, *auth)),
          {k: out.get(k) for k in out if k not in (*allowed, *auth)})
    check("代理：指向内网的域名拦下", all(re.match(r"HTTP/1\.1 (403|502)", out.get(k, "")) for k in named), {k: out.get(k) for k in named})
    check("代理：没有或不对的密码拦下", all(out.get(k, "").startswith("HTTP/1.1 407") for k in auth), {k: out.get(k) for k in auth})
    net = report.get("net", {})
    check("代理：统计回得来", net.get("blocked", 0) >= 8 and net.get("requests", 0) >= 10, net)
    check("代理：任务结束后令牌收回", not path_exists(f"{TOKENS}/{job}.json"), state.get("state"))


def t_rate():
    _, _, report = run(RATE, limit=90)
    out = found(report["tail"]) or {}
    check("限速：同一网站约每秒一次", out.get("seconds", 0) >= 3.0 and set(out.get("codes", [])) == {200}, out)


def t_jobs_apart():
    listener, _ = start(LISTENER, chat=B)
    scanner, _ = start(SCANNER, chat=A)
    time.sleep(1)
    control = root("docker", "exec", "ling-job-" + listener, "/usr/local/bin/python", "-c",
                   "import socket,time;time.sleep(2);s=socket.create_connection(('127.0.0.1',8080),3);print('ok')")
    ended(scanner, 60)
    report = finish(scanner)
    state = ended(listener, 60)
    other = finish(listener)
    check("任务之间：对照组自己连得上", control == "ok", control)
    check("任务之间：扫不到别的任务", found(report["tail"]) == [], found(report["tail"]))
    check("任务之间：别的任务没被连到", found(other["tail"]) == 1, (state.get("state"), found(other["tail"])))


def t_inside():
    for chat, name in ((A, "a"), (B, "b")):
        folder = ARCHIVE / chat
        folder.mkdir(exist_ok=True)
        (folder / f"marker-{name}.txt").write_text(name)
    try:
        _, _, first = run(PROBE, chat=A)
        out = found(first["tail"]) or {}
        _, _, second = run(PROBE, chat=B)
        check("越权：能力只有给定的六项", out.get("能力") == "00000000000000eb", out.get("能力"))
        check("越权：不能提权", out.get("不可提权") == "1", out.get("不可提权"))
        check("越权：确实在隔离内核里", "gvisor" in out.get("内核", ""), out.get("内核"))
        check("越权：摸不到 docker 和令牌目录", out.get("docker接口") is False and out.get("令牌目录") is False, out)
        check("越权：不能挂载、建设备、换根、开命名空间", all(out.get(k) == "PermissionError" for k in ("挂载", "建块设备", "换根", "新命名空间")), out)
        check("越权：存档区写不进", all(out.get(k) == "OSError" for k in ("写共用存档", "写聊天存档")), out)
        check("越权：只看得到自己聊天的存档", out.get("聊天存档内容") == ["marker-a.txt"] and (found(second["tail"]) or {}).get("聊天存档内容") == ["marker-b.txt"],
              (out.get("聊天存档内容"), (found(second["tail"]) or {}).get("聊天存档内容")))
    finally:
        for chat in (A, B):
            shutil.rmtree(ARCHIVE / chat)


def t_install():
    _, state, report = run(INSTALL, limit=480)
    out = found(report.get("tail", "")) or {}
    print(report.get("tail", "")[-1500:], flush=True)
    check("装软件：pip、apt、npm、git 都成功", out and all(code == 0 for code in out.values()), out)
    installed = report.get("installed", {})
    check("装软件：记下了装过什么", any(n.startswith("cowsay==") for n in installed.get("pip", [])) and any(n.startswith("cowsay=") and "==" not in n for n in installed.get("apt", []))
          and any(n.startswith("is-odd@") for n in installed.get("npm", [])), {k: v[:8] for k, v in installed.items()})
    check("装软件：上网统计", report.get("net", {}).get("requests", 0) > 0, report.get("net"))
    check("装软件：正常结束", state.get("state") == "finished", state.get("state"))


def t_fill():
    free = shutil.disk_usage("/").free
    job, reply = start(FILL)
    state = ended(job, 180)
    during = shutil.disk_usage("/").free
    report = finish(job)
    out = found(report.get("tail", "")) or {}
    check("写满：停在 2GB", 1800 <= out.get("mb", 0) <= 2048 and out.get("error") == "OSError", out)
    check("写满：退出记录和输出都留下了", state.get("state") == "finished" and state.get("exit_code") == 0, state.get("state"))
    check("写满：硬盘用量读得到", report.get("disk_mb", 0) >= 1800, report.get("disk_mb"))
    check("写满：服务器硬盘最多少 2GB 多", free - during <= 2300 * 1024 * 1024, (free - during) // (1024 * 1024))


def t_root_fill():
    free = shutil.disk_usage("/").free
    job, _ = start(ROOT_FILL)
    state = ended(job, 120)
    during = shutil.disk_usage("/").free
    report = finish(job)
    wrote = [int(m) for m in re.findall(r"wrote (\d+)", report.get("tail", ""))]
    check("写根目录：受内存上限管住", state.get("oom") is True and max(wrote or [0]) <= 1536, (wrote[-1:] or None, state.get("state"), state.get("oom"), state.get("exit_code")))
    check("写根目录：服务器硬盘没有被写", free - during <= 2300 * 1024 * 1024, (free - during) // (1024 * 1024))


def t_memory():
    job, _ = start(MEMORY)
    state = ended(job, 120)
    report = finish(job)
    held = [int(m) for m in re.findall(r"held (\d+)", report.get("tail", ""))]
    check("内存：超过 1.5GB 被杀", held and max(held) <= 1536, held[-1:])
    check("内存：报告里写明是内存不够", state.get("oom") is True, state)
    check("内存：被杀之后结果还收得回", "tail" in report and bool(report.get("tail")), str(report)[:200])


def t_stop():
    job, _ = start(ESCAPE)
    time.sleep(12)
    before = status(job)
    logged = before.get("tail", "").count("got")
    check("叫停前：任务在跑，联网在下载", before.get("state") == "running" and logged > 0, (before.get("state"), logged))
    stop = broker({"action": "stop", "id": job, "why": "cancel"})
    time.sleep(4)
    left = root("docker", "exec", "ling-job-" + job, "/usr/local/bin/python", "-c",
                "import os;print([p for p in os.listdir('/proc') if p.isdigit() and p!=str(os.getpid())])")
    networks = root("docker", "inspect", "--format", "{{json .NetworkSettings.Networks}}", "ling-job-" + job)
    after = status(job)
    check("叫停：回复成功", stop.get("ok") is True, stop)
    check("叫停：逃出进程组的也杀干净", left == "['1']", left)
    check("叫停：网络断开", networks in ("{}", "null"), networks)
    check("叫停：令牌收回", not path_exists(f"{TOKENS}/{job}.json"))
    check("叫停：状态是已停", after.get("state") == "stopped", after.get("state"))
    time.sleep(3)
    report = finish(job)
    check("叫停：结果收得回", "started" in report.get("tail", ""), report.get("tail", "")[-120:])
    check("叫停：上网记录留下了", bool(root("cat", f"{NET}/{job}.jsonl")), root("cat", f"{NET}/{job}.jsonl")[-300:])


def t_deadline(source):
    image = json.loads(root("cat", "/etc/ling-sandbox.json"))["job_image"]
    folder = Path(tempfile.mkdtemp(prefix="ling-job-test-", dir="/tmp"))
    name = "ling-job-read-" + uuid.uuid4().hex
    try:
        work = folder / "work"
        work.mkdir()
        work.chmod(0o777)
        (work / "job.py").write_text(ESCAPE.split("print(\"started\"")[0] + "time.sleep(60)\n")
        (folder / "supervisor.py").write_text((source / "job_supervisor.py").read_text().replace("LIMIT_SECONDS = 1500", "LIMIT_SECONDS = 8"))
        root("docker", "run", "--detach", "--pull=never", "--name", name, "--runtime=ling-runsc-job", "--network=none", "--cap-drop=ALL", "--cap-add=KILL",
             "--security-opt=no-new-privileges:true", "--user=0:0", "--cpus=1", "--memory=512m", "--log-driver=none",
             "--mount", f"type=bind,source={work},target=/work", "--mount", f"type=bind,source={folder}/supervisor.py,target=/opt/job_supervisor.py,readonly",
             image, "/usr/local/bin/python", "-I", "/opt/job_supervisor.py")
        time.sleep(15)
        record = root("cat", str(work / ".job/exit.json"))
        left = root("docker", "exec", name, "/usr/local/bin/python", "-c", "import os;print([p for p in os.listdir('/proc') if p.isdigit() and p!=str(os.getpid())])")
        check("到点：容器自己到时间就杀", json.loads(record or "{}").get("killed") is True, record)
        check("到点：连逃出去的也杀干净", left == "['1']", left)
    finally:
        root("docker", "rm", "-f", name)
        if str(folder).startswith("/tmp/ling-job-test-"):
            root("rm", "-rf", str(folder))


REAP = ("import importlib.machinery,json;j=importlib.machinery.SourceFileLoader('j','/usr/local/libexec/ling-sandbox/job').load_module();"
        "j.STOP_AFTER,j.REMOVE_AFTER=%d,%d;print(json.dumps(j.reap()))")


def t_reap():
    job, _ = start(SLEEP)
    time.sleep(8)
    first = json.loads(root("/usr/bin/python3", "-I", "-c", REAP % (5, 1000)))
    after = status(job)
    networks = root("docker", "inspect", "--format", "{{json .NetworkSettings.Networks}}", "ling-job-" + job)
    check("定时清理：到点停掉并断网", job in first["stopped"] and after.get("state") == "stopped" and networks in ("{}", "null"), (first, after.get("state"), networks))
    check("定时清理：令牌收回", not path_exists(f"{TOKENS}/{job}.json"))
    time.sleep(8)
    second = json.loads(root("/usr/bin/python3", "-I", "-c", REAP % (5, 12)))
    started.discard(job)
    check("定时清理：到点删容器和盘", job in second["removed"] and not path_exists(f"{JOBS}/{job}") and status(job).get("state") == "gone", second)
    other, _ = start(SLEEP)
    root("docker", "rm", "-f", "ling-job-" + other)
    started.discard(other)
    deadline = time.time() + 45
    while path_exists(f"{JOBS}/{other}") and time.time() < deadline:
        time.sleep(1)
    check("定时清理：没有容器的盘和令牌自动清掉（真定时器）", not path_exists(f"{JOBS}/{other}") and not path_exists(f"{TOKENS}/{other}.json"), f"还剩 {deadline - time.time():.0f} 秒")


def jobs_of(pairs, code):
    return [start(code, chat=chat) for chat in pairs]


def t_limits():
    jobs = jobs_of([A, A], SPIN)
    third = start(SPIN, chat=A)[1]
    jobs += jobs_of([B, B, C], SPIN)
    sixth = start(SPIN, chat=D)[1]
    try:
        check("并发：同一聊天第 3 个被拦", third.get("error") == "chat_busy", third)
        check("并发：全部 5 个都开起来", all(reply.get("ok") for _, reply in jobs), [reply for _, reply in jobs if not reply.get("ok")])
        check("并发：第 6 个被拦", sixth.get("error") == "busy", sixth)
        job = jobs[0][0]
        pid = root("docker", "inspect", "--format", "{{.State.Pid}}", "ling-job-" + job)
        group = root("cat", f"/proc/{pid}/cgroup")
        check("资源：容器落在任务专用资源组里", "ling-jobs.slice" in group, group)
        check("资源：总内存上限 4.5GB", (SLICE / "memory.max").read_text().strip() == str(int(4.5 * 1024 ** 3)), (SLICE / "memory.max").read_text().strip())
        check("资源：总 CPU 上限 3 核", (SLICE / "cpu.max").read_text().split()[0] == "300000", (SLICE / "cpu.max").read_text().strip())
        scope = next(iter(SLICE.glob("docker-*.scope")), None)
        check("资源：单个任务 1 核 1.5GB", scope is not None and (scope / "memory.max").read_text().strip() == str(1536 * 1024 ** 2) and (scope / "cpu.max").read_text().split()[0] == "100000",
              scope and ((scope / "memory.max").read_text().strip(), (scope / "cpu.max").read_text().strip()))
        def usage():
            return int(re.search(r"usage_usec (\d+)", (SLICE / "cpu.stat").read_text())[1])
        began, time0 = usage(), time.time()
        time.sleep(12)
        cores = (usage() - began) / 1e6 / (time.time() - time0)
        check("资源：5 个任务全速跑时 CPU 不超 3 核", cores <= 3.2, round(cores, 2))
    finally:
        for job, reply in jobs:
            if reply.get("ok"):
                broker({"action": "remove", "id": job})
                started.discard(job)


def t_total_memory():
    if not any(r["name"] == "资源：容器落在任务专用资源组里" and r["ok"] for r in results):
        return check("资源：总内存实测", False, "资源组没生效，为了线上安全不跑这一项")
    jobs = jobs_of([A, A, B, B, C], HOLD)
    time.sleep(30)
    states = [status(job) for job, _ in jobs]
    peak = int((SLICE / "memory.peak").read_text()) if (SLICE / "memory.peak").exists() else 0
    for job, reply in jobs:
        if reply.get("ok"):
            broker({"action": "remove", "id": job})
            started.discard(job)
    killed = sum(s.get("oom") is True for s in states)
    check("资源：5 个任务合计超过 4.5GB 时只杀超的", 1 <= killed <= 4, [(s.get("state"), s.get("oom")) for s in states])
    check("资源：合计没有超过 4.5GB（内核会多记几页）", peak <= int(4.5 * 1024 ** 3 * 1.01), peak // (1024 * 1024))
    check("资源：服务器可用内存一直够", not guard["tripped"], guard["lowest"] // (1024 * 1024))


def t_hostile():
    job, state, report = run(HOSTILE)
    names = [a["name"] for a in report.get("artifacts", [])]
    check("恶意产出：链接、管道、超大、坏名字都不收", names == ["ok.txt"], names)
    check("恶意产出：同名脚本骗不到收集程序", "tail" in report and "hijacked" not in str(report)[:2000], state.get("state"))
    check("恶意产出：进度文件是链接时读不到内容", "root:" not in str(state), state.get("progress"))


def t_many():
    _, _, report = run(MANY, limit=120)
    print(report.get("tail", "")[-200:], flush=True)
    count = found(report.get("tail", ""))
    check("进程数：有上限（256）", count is not None and count <= 256, count)


def t_bad_requests():
    bad = [{"action": "start", "id": "../../etc"}, {"action": "nope", "id": "a" * 32}, {"action": "status", "id": "../x"},
           {"action": "remove", "id": "a" * 32, "extra": 1}, {"action": "stop", "id": "a" * 32, "why": "x"},
           {"action": "start", "id": "a" * 32, "chat": "../../", "code": "", "files": {}, "token": "b" * 32},
           {"action": "start", "id": "a" * 32, "chat": "c" * 16, "code": "", "files": {"../x": ""}, "token": "b" * 32}]
    replies = [broker(request) for request in bad]
    check("坏请求：全部拒绝", all("error" in reply for reply in replies), [reply.get("error") for reply in replies])
    other = sh("sudo", "-n", BROKER, "something").stdout.decode()
    check("坏请求：命令行参数只认 reap", "error" in other, other[:120])


def main():
    source, output = Path(sys.argv[1]), Path(sys.argv[2])
    tests = {"basic": t_basic, "direct": t_direct, "proxy": t_proxy, "rate": t_rate, "apart": t_jobs_apart, "inside": t_inside, "bad": t_bad_requests,
             "hostile": t_hostile, "many": t_many, "stop": t_stop, "deadline": lambda: t_deadline(source), "reap": t_reap, "fill": t_fill, "rootfill": t_root_fill,
             "memory": t_memory, "limits": t_limits, "total": t_total_memory, "install": t_install}
    chosen = sys.argv[3:] or list(tests)
    napcat = root("docker", "inspect", "--format", "{{.State.StartedAt}}", "napcat")
    bot = sh("systemctl", "show", "ling-bot", "-p", "ActiveEnterTimestamp", "--value").stdout
    threading.Thread(target=watch_memory, daemon=True).start()
    began = time.time()
    try:
        for name in chosen:
            print(f"== {name}", flush=True)
            try:
                tests[name]()
            except Exception as error:
                check(f"{name}：测试本身出错", False, f"{type(error).__name__} {error}")
            finally:
                clean_all()
    finally:
        guard["stop"] = True
        clean_all()
    check("收尾：线上没被碰过", napcat == root("docker", "inspect", "--format", "{{.State.StartedAt}}", "napcat")
          and bot == sh("systemctl", "show", "ling-bot", "-p", "ActiveEnterTimestamp", "--value").stdout and sh("systemctl", "is-active", "--quiet", "ling-bot").returncode == 0)
    check("收尾：没有留下任务容器", root("docker", "ps", "-aq", "--filter", "label=ling.job=true") == "")
    check("收尾：没有留下临时盘和令牌", root("ls", "-A", JOBS) == "" and root("ls", "-A", TOKENS) == "")
    failed = [r for r in results if not r["ok"]]
    summary = {"total": len(results), "failed": len(failed), "seconds": round(time.time() - began), "lowest_available_mb": guard["lowest"] // (1024 * 1024), "tripped": guard["tripped"], "results": results}
    output.write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    print(f"一共 {len(results)} 项，失败 {len(failed)} 项，用时 {summary['seconds']} 秒，期间服务器可用内存最低 {summary['lowest_available_mb']}MB", flush=True)


if __name__ == "__main__":
    main()
