#!/usr/bin/env bash
# ⛔ 已废弃（2026-11-09）：两条止损线这套口径已被用户取消，请勿再执行本脚本。
#    现行部署脚本：bash jietuo_dt_system/deploy_no_stopline.sh
#
# 两条止损线改造（心理止损值 / 个股止损价）一键部署
# 用法：bash jietuo_dt_system/deploy_two_lines.sh
set -e
cd "$(dirname "$0")"

SRV=ubuntu@118.25.46.83
DST=/home/ubuntu/jietuo/jietuo_dt_system
BAK=_bak_$(date +%Y%m%d_%H%M)

echo "== 1/3 服务器端备份 =="
expect /tmp/jtssh.exp "cd $DST && mkdir -p $BAK/static && cp watch.py watch_monitor.py $BAK/ && cp static/index.html static/guide_t.html $BAK/static/ && echo backup-ok:$BAK"

echo "== 2/3 上传 4 个文件（经 /tmp 中转）=="
cp watch.py watch_monitor.py /tmp/
cp static/index.html static/guide_t.html /tmp/
expect /tmp/jtscp_up.exp /tmp/watch.py $DST/watch.py
expect /tmp/jtscp_up.exp /tmp/watch_monitor.py $DST/watch_monitor.py
expect /tmp/jtscp_up.exp /tmp/index.html $DST/static/index.html
expect /tmp/jtscp_up.exp /tmp/guide_t.html $DST/static/guide_t.html

echo "== 3/3 重启 =="
expect /tmp/jtssh.exp "cd $DST && bash restart_all.sh"

echo "== 校验 =="
expect /tmp/jtssh.exp "cd $DST && md5sum watch.py watch_monitor.py static/index.html static/guide_t.html engine/signal_engine.py && ss -ltnp | grep 8905"
curl -s -o /dev/null -w "首页 %{http_code}\n" -m 15 https://saidao.yanming.site/jietuo/
curl -s -o /dev/null -w "手册 %{http_code}\n" -m 15 https://saidao.yanming.site/jietuo/guide_t.html
echo "本地 md5 对照："
md5 watch.py watch_monitor.py static/index.html static/guide_t.html
