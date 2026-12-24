"""Container-only Python runner. The entire filesystem is disposable."""
import base64
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path

job = json.load(sys.stdin)
Path("/work/input").mkdir(exist_ok=True)
Path("/work/output").mkdir(exist_ok=True)
for name, encoded in job["files"].items():
    (Path("/work/input") / name).write_bytes(base64.b64decode(encoded, validate=True))
Path("/work/main.py").write_text(job["code"], encoding="utf8")
began = time.monotonic()
proc = subprocess.Popen([sys.executable, "-u", "/work/main.py"], cwd="/work",
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
selector = selectors.DefaultSelector()
selector.register(proc.stdout, selectors.EVENT_READ)
chunks = bytearray()
status = "completed"
while selector.get_map():
    if time.monotonic() - began > job["timeout"]:
        status = "timeout"
        break
    for key, _ in selector.select(0.1):
        piece = os.read(key.fileobj.fileno(), 8192)
        if not piece:
            selector.unregister(key.fileobj)
            continue
        chunks.extend(piece)
        if len(chunks) > 65536:
            status = "output_limit"
            break
    if status != "completed":
        break
if status != "completed":
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
try:
    code = proc.wait(timeout=max(0.1, job["timeout"] - (time.monotonic() - began)))
except subprocess.TimeoutExpired:
    os.killpg(proc.pid, signal.SIGKILL)
    code = proc.wait()
    status = "timeout"
selector.close()
proc.stdout.close()
print(json.dumps({"status": status, "exit_code": code,
                  "stdout": chunks[:65536].decode("utf8", "replace"),
                  "seconds": round(time.monotonic() - began, 3)}, ensure_ascii=False))
