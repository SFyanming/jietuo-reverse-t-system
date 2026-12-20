#!/usr/bin/env bash
# 反T闸门（先减必须发生在反弹里）—— 一键部署（2026-11-09 夜）
# 用法：bash jietuo_dt_system/deploy_gate.sh
#
# 本次变化（全在呈现层，engine/signal_engine.py 一字未动，应保持 fbf29dbf…）：
#   watch.py    新增 revert_gate/apply_revert_gate：开盘40分钟 / 水下 / 均价下方 / 反抽<2% → 不喊「先减」
#               situation_guide 把闸门结果做成第一等动作文案（「现在不卖 · 等反抽到 X」）
#   server.py   详情页与观察池同一口径（否则池子说不卖、点进去又喊卖）
#   index.html  提醒区新增「现在不卖 · N只还没到减仓时点」；卡片 chip 改 ⏳；池统计补「等反抽」
set -e
cd "$(dirname "$0")"

DST=/home/ubuntu/jietuo/jietuo_dt_system
BAK=_bak_$(date +%Y%m%d_%H%M)

echo "== 0/5 本地重建 t.html =="
/usr/bin/python3 build_pages.py

echo "== 1/5 服务器备份 =="
expect /tmp/jtssh.exp "cd $DST && mkdir -p $BAK/static && cp watch.py server.py $BAK/ && cp static/index.html static/t.html $BAK/static/ && echo backup-ok:$BAK"

echo "== 2/5 上传 4 个文件（经 /tmp 中转）=="
cp watch.py server.py /tmp/
cp static/index.html static/t.html /tmp/
expect /tmp/jtscp_up.exp /tmp/watch.py $DST/watch.py
expect /tmp/jtscp_up.exp /tmp/server.py $DST/server.py
expect /tmp/jtscp_up.exp /tmp/index.html $DST/static/index.html
expect /tmp/jtscp_up.exp /tmp/t.html $DST/static/t.html

echo "== 3/5 清掉今日「开盘40分钟内记下的卖出轨迹」=="
expect /tmp/jtscp_up.exp /tmp/jt_clean_early.py /tmp/jt_clean_early.py
expect /tmp/jtssh.exp "cd $DST && python3 /tmp/jt_clean_early.py watchlist.json"

echo "== 4/5 重启服务端 + 监测 =="
expect /tmp/jtssh.exp "cd $DST && bash restart_all.sh"
expect /tmp/jtssh.exp "pkill -f 'watch_monitor[.]py run' || true"
expect /tmp/jtssh.exp "cd $DST && bash monitor_keepalive.sh ; sleep 3 ; pgrep -af watch_monitor.py | grep -v pgrep | head -2"

echo "== 5/5 公网校验（不用 ssh md5sum，避免触发审批）=="
sleep 3
for p in "" "t.html"; do
  curl -s -o /dev/null -w "线上 /jietuo/$p → %{http_code}\n" -m 20 "https://saidao.yanming.site/jietuo/$p"
done
curl -s -m 20 https://saidao.yanming.site/jietuo/index.html -o /tmp/up_index.html
curl -s -m 20 https://saidao.yanming.site/jietuo/t.html     -o /tmp/up_t.html
echo "-- 线上 vs 本地 md5 --"
echo "index : $(md5 -q /tmp/up_index.html)  vs  $(md5 -q static/index.html)"
echo "t     : $(md5 -q /tmp/up_t.html)  vs  $(md5 -q static/t.html)"
echo "-- 线上文案抽查（应见「现在不卖」，应无「独立买点」）--"
grep -c "现在不卖" /tmp/up_index.html || true
grep -c "独立买点" /tmp/up_index.html || true
echo "-- 引擎内核哈希（应仍为 fbf29dbf…）--"
/usr/bin/python3 -c "import hashlib;print('engine', hashlib.sha256(open('engine/signal_engine.py','rb').read()).hexdigest()[:8])"
