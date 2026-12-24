#!/bin/bash
# 装任务沙箱的服务器部分。不碰现役的翎，插件那边的 job_enabled 打开之前没有人会用到它。
# 用法：把 ops/sandbox 传到 $1，然后 bash install_job.sh $1。可以重复执行。
set -euo pipefail
SRC=${1:?stage folder}
LIB=/usr/local/libexec/ling-sandbox
# docker build 的 FROM 不认 sha256 编号，用同一张镜像的标签
BASE=$(sudo -n docker image inspect --format '{{index .RepoTags 0}}' "$(/usr/bin/python3 -c "import json;print(json.load(open('/etc/ling-sandbox.json'))['image'])")")

echo "== user, folders"
getent group ling-net >/dev/null || sudo -n groupadd --system ling-net
id ling-net >/dev/null 2>&1 || sudo -n useradd --system --gid ling-net --no-create-home --shell /usr/sbin/nologin ling-net
sudo -n install -d -m 0700 -o root -g root /var/lib/ling-sandbox/jobs
sudo -n install -d -m 0750 -o ling-net -g ling-net /var/lib/ling-sandbox/net
echo 'd /run/ling-sandbox 0755 root root -
d /run/ling-sandbox/job-tokens 0750 root ling-net -' | sudo -n tee /etc/tmpfiles.d/ling-sandbox.conf >/dev/null
sudo -n systemd-tmpfiles --create /etc/tmpfiles.d/ling-sandbox.conf

echo "== network"
sudo -n docker network inspect ling-jobs >/dev/null 2>&1 || sudo -n docker network create --driver bridge --internal \
  --subnet 172.30.0.0/24 --gateway 172.30.0.1 -o com.docker.network.bridge.name=br-lingjobs \
  -o com.docker.network.bridge.enable_icc=false ling-jobs   # 同一张网上的任务之间也不能互连
# ufw 按顺序匹配。放行 22 端口的规则对所有来源生效，这两条必须排在它前面，11-08 实测任务连得上服务器的 SSH
sudo -n ufw insert 1 allow in on br-lingjobs to 172.30.0.1 port 3128 proto tcp comment 'ling job proxy' | tail -1
sudo -n ufw insert 2 deny in on br-lingjobs comment 'ling job network reaches nothing else here' | tail -1

echo "== docker runtime (reload only, NapCat keeps running)"
BEFORE=$(sudo -n docker inspect --format '{{.State.StartedAt}}' napcat)
sudo -n cp -n /etc/docker/daemon.json /etc/docker/daemon.json.before-job
sudo -n /usr/bin/python3 - <<'PY'
import json
path = '/etc/docker/daemon.json'
cfg = json.load(open(path))
base = cfg['runtimes']['ling-runsc']
# 根文件系统的改动算进容器内存，装多了就被内存上限拦下，写不满服务器硬盘
cfg['runtimes']['ling-runsc-job'] = {'path': base['path'], 'runtimeArgs': [*base['runtimeArgs'], '--overlay2=root:memory']}
json.dump(cfg, open(path, 'w'), indent=2)
PY
sudo -n systemctl reload docker
sleep 2
[ "$BEFORE" = "$(sudo -n docker inspect --format '{{.State.StartedAt}}' napcat)" ] && echo "napcat untouched"
sudo -n docker info --format '{{json .Runtimes}}' | grep -q ling-runsc-job && echo "runtime registered"

echo "== image"
BUILD=$(mktemp -d)
cp "$SRC"/job-image/* "$SRC"/job_supervisor.py "$SRC"/job_collect.py "$BUILD"/
sudo -n docker build --quiet --build-arg BASE="$BASE" -t ling-sandbox-job:20261108 "$BUILD"
rm -rf "$BUILD"
JOB_IMAGE=$(sudo -n docker image inspect --format '{{.Id}}' ling-sandbox-job:20261108)
echo "job_image=$JOB_IMAGE"
JOB_IMAGE=$JOB_IMAGE sudo -n -E /usr/bin/python3 - <<'PY'
import json, os
path = '/etc/ling-sandbox.json'
cfg = json.load(open(path))
cfg.update(job_image=os.environ['JOB_IMAGE'], job_runtime='ling-runsc-job', job_network='ling-jobs', job_proxy='http://172.30.0.1:3128')
json.dump(cfg, open(path, 'w'))
PY

echo "== programs and units"
sudo -n install -m 0755 -o root -g root "$SRC/job.py" "$LIB/job"
sudo -n install -m 0755 -o root -g root "$SRC/job_proxy.py" "$LIB/job_proxy"
for unit in ling-jobs.slice ling-job-reap.service ling-job-reap.timer ling-job-proxy.service; do
  sudo -n install -m 0644 -o root -g root "$SRC/$unit" "/etc/systemd/system/$unit"
done
sudo -n systemctl daemon-reload
sudo -n systemctl enable --now ling-job-proxy.service ling-job-reap.timer
sleep 2
systemctl is-active ling-job-proxy.service ling-job-reap.timer
ss -Hltn '( sport = :3128 )'
