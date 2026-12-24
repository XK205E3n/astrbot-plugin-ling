#!/bin/bash
# 在服务器上装宿主 AstrBot（固定版本），独立目录 /opt/ling-bot。幂等，可重复跑。
set -euo pipefail
ROOT=/opt/ling-bot
UV=uv
mkdir -p "$ROOT"
cd "$ROOT" || exit 1
[ -d .venv ] || "$UV" venv -q --python 3.12 .venv
"$UV" pip install -q --python .venv/bin/python --index-url http://mirrors.tencentyun.com/pypi/simple astrbot==4.29.3 msgpack rapidocr==3.10.0 onnxruntime==1.31.1 opencv-python-headless==5.0.0.93 shapely==2.2.0 pyclipper==1.4.0 omegaconf==2.4.0   # msgpack：后台页面读旧 MaiBot 消息原文。其余是识图 OCR，轮子自带 PP-OCRv6 小档
mkdir -p root
cd root || exit 1
[ -f .astrbot ] || ../.venv/bin/astrbot init -y > /dev/null
echo "installed: $(../.venv/bin/python -c 'import importlib.metadata as m; print(m.version("astrbot"))')"
