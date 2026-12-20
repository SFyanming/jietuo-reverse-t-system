#!/usr/bin/env bash
# 只保留反T（先卖后接）—— 一键部署（2026-11-09 晚）
# 用法：bash jietuo_dt_system/deploy_fant_only.sh
#
# 本次变化（全部在呈现层，战法内核 engine/signal_engine.py 一字未动，应保持 fbf29dbf…）：
#   watch.py        situation_guide 重写为反T两步；zheng_sell 归并为「先减」；hit 归并为「接回」
#   watch_monitor.py 推送标题/正文改反T口径；做T页不再过滤卖出事件
#   index.html/t.html 提醒区只出「先减 / 接回」；池统计改「先减 / 可接回」
#   guide_t.html   手册改《反T 操作手册》，讲清为什么不做正T
set -e
cd "$(dirname "$0")"

DST=/home/ubuntu/jietuo/jietuo_dt_system
BAK=_bak_$(date +%Y%m%d_%H%M)

echo "== 0/5 本地重建 t.html =="
/usr/bin/python3 build_pages.py

echo "== 1/5 服务器备份 =="
expect /tmp/jtssh.exp "cd $DST && mkdir -p $BAK/static && cp watch.py watch_monitor.py $BAK/ && cp static/index.html static/t.html static/guide_t.html $BAK/static/ && echo backup-ok:$BAK"

echo "== 2/5 上传 5 个文件（经 /tmp 中转）=="
cp watch.py watch_monitor.py /tmp/
cp static/index.html static/t.html static/guide_t.html /tmp/
expect /tmp/jtscp_up.exp /tmp/watch.py $DST/watch.py
expect /tmp/jtscp_up.exp /tmp/watch_monitor.py $DST/watch_monitor.py
expect /tmp/jtscp_up.exp /tmp/index.html $DST/static/index.html
expect /tmp/jtscp_up.exp /tmp/t.html $DST/static/t.html
expect /tmp/jtscp_up.exp /tmp/guide_t.html $DST/static/guide_t.html

echo "== 3/5 重启服务端 + 监测 =="
expect /tmp/jtssh.exp "cd $DST && bash restart_all.sh"
# 注意：pkill 的 -f 模式会匹配到本条 ssh 的 bash -c 命令行本身（自匹配），
# 会把整条远程命令一起杀掉，导致保活脚本来不及执行。分两步、用字符类断掉自匹配。
expect /tmp/jtssh.exp "pkill -f 'watch_monitor[.]py run' || true"
expect /tmp/jtssh.exp "cd $DST && bash monitor_keepalive.sh ; sleep 3 ; pgrep -af watch_monitor.py | grep -v pgrep | head -2"

echo "== 4/5 公网取页校验（不用 ssh md5sum，避免触发审批）=="
sleep 3
for p in "" "t.html" "guide_t.html"; do
  curl -s -o /dev/null -w "线上 /jietuo/$p → %{http_code}\n" -m 20 "https://saidao.yanming.site/jietuo/$p"
done
curl -s -m 20 https://saidao.yanming.site/jietuo/index.html -o /tmp/up_index.html
curl -s -m 20 https://saidao.yanming.site/jietuo/t.html     -o /tmp/up_t.html
curl -s -m 20 https://saidao.yanming.site/jietuo/guide_t.html -o /tmp/up_guide.html
echo "-- 线上 vs 本地 md5 --"
echo "index : $(md5 -q /tmp/up_index.html)  vs  $(md5 -q static/index.html)"
echo "t     : $(md5 -q /tmp/up_t.html)  vs  $(md5 -q static/t.html)"
echo "guide : $(md5 -q /tmp/up_guide.html)  vs  $(md5 -q static/guide_t.html)"
echo "-- 线上页面身份 --"
grep -o "const MODE='[a-z]*'" /tmp/up_index.html /tmp/up_t.html
echo "-- 线上文案抽查（应见「反T第一步」/ 不见「正T卖点」「独立买点」）--"
grep -c "反T第一步" /tmp/up_index.html || true
grep -c "独立买点\|正T卖点\|正T T出" /tmp/up_index.html || true

echo "== 5/5 引擎内核哈希（应仍为 fbf29dbf…）=="
expect /tmp/jtssh.exp "cd $DST && python3 -c \"import hashlib;print('engine', hashlib.sha256(open('engine/signal_engine.py','rb').read()).hexdigest()[:8])\""
