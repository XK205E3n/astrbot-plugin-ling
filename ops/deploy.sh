#!/bin/bash
# 把 plugins/ling_core 部署到服务器并重启 ling-bot（只影响新项目，不碰 maibot / NapCat）。
# 用法（在仓库根目录）：bash ops/deploy.sh
set -euo pipefail
SSH="ssh -o BatchMode=yes "${LING_SSH_TARGET:-user@your-server-ip}""
tar -czf - --exclude=__pycache__ -C plugins ling_core | MSYS_NO_PATHCONV=1 $SSH 'set -euo pipefail
P=/opt/ling-bot/root/data/plugins
TS=$(date +%Y%m%dT%H%M%S)
if [ -d $P/ling_core ]; then
  sudo -n tar -czf /opt/ling-bot/backups/ling_core-$TS.tar.gz -C $P ling_core      # backups 目录属 root
  rm -rf -- $P/ling_core
fi
mkdir -p $P
tar -xzf - -C $P
sudo -n systemctl restart ling-bot
sleep 20
systemctl is-active ling-bot
journalctl -u ling-bot --since "-30 sec" --no-pager -o cat | sed "s/\x1b\[[0-9;]*m//g" | grep -aE "ling_core|Traceback|ERRO" | tail -15'
