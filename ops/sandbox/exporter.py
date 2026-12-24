"""Export only bounded, regular files from /work/output, never follow links."""
import base64
import json
import os
import re
import stat
from pathlib import Path

IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
TEXTS = {".txt", ".csv", ".json", ".md", ".py"}
out = []
total = 0
root = Path("/work/output")
if root.is_symlink() or not root.is_dir():
    print("[]")
    raise SystemExit(0)
for path in sorted(root.iterdir()):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", path.name):
        continue
    suffix = path.suffix.lower()
    if suffix not in IMAGES | TEXTS:
        continue
    limit = (8 if suffix in IMAGES else 2) * 1024 * 1024  # 长图、动图单张 8MB
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        continue
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            continue
        data = source.read(limit + 1)
    if len(data) > limit:
        continue
    total += len(data)
    if total > 16 * 1024 * 1024 or len(out) >= 6:
        break
    out.append({"name": path.name, "data": base64.b64encode(data).decode()})
print(json.dumps(out))
