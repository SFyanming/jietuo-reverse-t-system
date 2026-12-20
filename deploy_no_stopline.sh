#!/usr/bin/env bash
# 取消「止损线 / 止损幅度」改造 —— 一键部署（2026-11-09）
# 用法：bash jietuo_dt_system/deploy_no_stopline.sh
#
# 改动内容：只保留「持仓成本 → 浮亏幅度」，不再有任何止损线/止损价/风险档。
# 涉及文件：watch.py / watch_monitor.py / server.py / static/index.html / static/guide_t.html
# 战法内核 engine/signal_engine.py 未动（应保持 fbf29dbf…）
set -e
cd "$(dirname "$0")"

DST=/home/ubuntu/jietuo/jietuo_dt_system
BAK=_bak_$(date +%Y%m%d_%H%M)

echo "== 1/4 服务器端备份 =="
expect /tmp/jtssh.exp "cd $DST && mkdir -p $BAK/static && cp watch.py watch_monitor.py server.py $BAK/ && cp static/index.html static/guide_t.html $BAK/static/ && echo backup-ok:$BAK"

echo "== 2/4 上传 5 个文件（经 /tmp 中转）=="
cp watch.py watch_monitor.py server.py /tmp/
cp static/index.html static/guide_t.html /tmp/
expect /tmp/jtscp_up.exp /tmp/watch.py $DST/watch.py
expect /tmp/jtscp_up.exp /tmp/watch_monitor.py $DST/watch_monitor.py
expect /tmp/jtscp_up.exp /tmp/server.py $DST/server.py
expect /tmp/jtscp_up.exp /tmp/index.html $DST/static/index.html
expect /tmp/jtscp_up.exp /tmp/guide_t.html $DST/static/guide_t.html

echo "== 3/4 重启（按 8905 端口 + cwd 精确停启）=="
expect /tmp/jtssh.exp "cd $DST && bash restart_all.sh"

echo "== 4/4 校验 =="
expect /tmp/jtssh.exp "cd $DST && md5sum watch.py watch_monitor.py server.py static/index.html static/guide_t.html engine/signal_engine.py"
curl -s -o /dev/null -w "首页 %{http_code}\n" -m 15 https://saidao.yanming.site/jietuo/
curl -s -o /dev/null -w "手册 %{http_code}\n" -m 15 https://saidao.yanming.site/jietuo/guide_t.html
echo "-- 本地 md5 对照（应与线上逐项一致）--"
md5 watch.py watch_monitor.py server.py static/index.html static/guide_t.html
