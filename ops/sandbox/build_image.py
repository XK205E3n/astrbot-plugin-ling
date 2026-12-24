"""Sandbox image v2 (fonts + common libraries + graphviz). Same rules as review/harness-20261104/mirror_build.py:
wheels only from the Tsinghua PyPI mirror, every file checked against pypi.org's sha256, image built with --network=none.
Runs on the server from review/sandbox-v2-20261107/src with runner.py, exporter.py, extract_fonts.py, matplotlibrc beside it.
Usage: build_image.py download | build <tag>"""
import concurrent.futures
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from packaging.utils import parse_sdist_filename, parse_wheel_filename

stage = Path('/opt/ling-bot/review/sandbox-v2-20261107')
image, src = stage / 'image', stage / 'src'
wheels, debs, fonts = image / 'wheels', image / 'debs', image / 'fonts'
PY = '/opt/ling-bot/.venv/bin/python'
INDEX = 'https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple'
BASE = 'python@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30'
OLD = ['pillow', 'numpy', 'pandas', 'matplotlib', 'pytest', 'beautifulsoup4', 'lxml', 'requests']
NEW = ['sympy', 'scipy', 'networkx', 'graphviz', 'wordcloud', 'opencv-python-headless', 'imageio', 'imageio-ffmpeg',
       'seaborn', 'openpyxl', 'qrcode']
PACKAGES = OLD + NEW + ['jieba']
SYSTEM = ['graphviz', 'fontconfig']


def pypi_sha(name, version, filename):
    for attempt in range(5):  # 11-07 服务器连 pypi.org 握手常超时，慢但能通
        try:
            with urllib.request.urlopen(f'https://pypi.org/pypi/{name}/{version}/json', timeout=90) as r:
                meta = json.load(r)
            return {item['filename']: item['digests']['sha256'] for item in meta['urls']}.get(filename)
        except OSError:
            if attempt == 4:
                raise
            time.sleep(5)


def verify(path):
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    if path.suffix == '.whl':
        name, version, _, _ = parse_wheel_filename(path.name)
    else:
        name, version = parse_sdist_filename(path.name)
    assert pypi_sha(str(name), str(version), path.name) == sha, path.name
    return {'file': path.name, 'sha256': sha, 'package': str(name), 'version': str(version)}


def download():
    for d in (wheels, debs, fonts):
        d.mkdir(parents=True, exist_ok=True)
    subprocess.run([PY, '-m', 'pip', 'download', '--only-binary=:all:', '--index-url', INDEX, '--dest', str(wheels),
                    *OLD, *NEW], check=True)
    sdists = stage / 'sdists'
    sdists.mkdir(exist_ok=True)
    # jieba 只发了源码包：校验源码包哈希后本地打成纯 Python 轮子。
    subprocess.run([PY, '-m', 'pip', 'download', '--no-deps', '--no-binary=:all:', '--index-url', INDEX,
                    '--dest', str(sdists), 'jieba'], check=True)
    sdist = next(sdists.glob('jieba-*.tar.gz'))
    built = subprocess.run([PY, '-m', 'pip', 'wheel', '--no-deps', '--index-url', INDEX, '--wheel-dir', str(wheels), str(sdist)],
                           check=True, capture_output=True, text=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        verified = list(pool.map(verify, [*sorted(p for p in wheels.glob('*.whl') if not p.name.startswith('jieba-')), sdist]))
    jieba = next(wheels.glob('jieba-*.whl'))
    verified.append({'file': jieba.name, 'sha256': hashlib.sha256(jieba.read_bytes()).hexdigest(), 'package': 'jieba',
                     'built_from': sdist.name, 'build_log_tail': built.stdout[-300:]})
    (stage / 'wheel-verification.json').write_text(json.dumps(verified, indent=1))
    # Debian 包在同一基础镜像的临时容器里只下载不安装；apt 自己校验仓库签名和包哈希。
    uid = f'{os.getuid()}:{os.getgid()}'
    script = ("set -e; sed -i 's#http://deb.debian.org#https://mirrors.tuna.tsinghua.edu.cn#g' "
              "/etc/apt/sources.list.d/debian.sources; apt-get update -qq; "
              f"apt-get install -y -qq --download-only --no-install-recommends {' '.join(SYSTEM)}; "
              f"cp /var/cache/apt/archives/*.deb /out/; chown -R {uid} /out")
    subprocess.run(['sudo', '-n', 'docker', 'run', '--rm', '--pull=never', '-v', f'{debs}:/out', BASE, 'bash', '-c', script],
                   check=True)
    for ttc in Path('/usr/share/fonts/opentype/noto').glob('*.ttc'):
        shutil.copy2(ttc, fonts / ttc.name)
    print('DOWNLOADED', len(verified), 'python files,', len(list(debs.glob('*.deb'))), 'debs,',
          len(list(fonts.glob('*.ttc'))), 'font collections', flush=True)


def build(tag):
    for name in ('runner.py', 'exporter.py', 'extract_fonts.py', 'matplotlibrc'):
        shutil.copy2(src / name, image / name)
    pip = ' '.join(PACKAGES)
    (image / 'Dockerfile').write_text(f"""FROM {BASE} AS deps
COPY wheels /wheels
RUN python -m pip install --no-cache-dir --no-index --find-links=/wheels --prefix=/install {pip}
COPY fonts /fonts
COPY extract_fonts.py /extract_fonts.py
RUN PYTHONPATH=/install/lib/python3.12/site-packages python /extract_fonts.py /fonts /fonts-out
FROM {BASE}
COPY debs /debs
RUN dpkg -i /debs/*.deb && rm -rf /debs
COPY --from=deps /install/ /usr/local/
COPY --from=deps /fonts-out/ /usr/local/share/fonts/noto/
COPY runner.py exporter.py matplotlibrc /opt/
RUN fc-cache -f && chmod 0555 /opt/runner.py /opt/exporter.py && chmod 0444 /opt/matplotlibrc
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MATPLOTLIBRC=/opt/matplotlibrc
USER 65534:65534
WORKDIR /work
CMD ["sleep", "80"]
""")
    subprocess.run(['sudo', '-n', 'docker', 'build', '--pull=false', '--network=none', '-t', tag, '.'], cwd=image, check=True)
    ident = subprocess.check_output(['sudo', '-n', 'docker', 'image', 'inspect', tag, '--format', '{{.Id}} {{.Size}}'], text=True)
    (stage / f'image-id-{tag.split(":")[1]}').write_text(ident)
    print('BUILT', tag, ident.strip(), flush=True)


if sys.argv[1] == 'download':
    download()
else:
    build(sys.argv[2])
