#!/usr/bin/env bash
# 反T卖出守卫 · 硬闸加固版 一键部署（2026-11-09 夜）
# 用法：bash jietuo_dt_system/deploy_hard_guard.sh
#
# 🚨 这个脚本的第 1 步是「跑回归测试」，不过就直接退出、一个字节都不上传。
#    用户原话：「如果学员按照你提醒的来操作，那就是非常大的亏损了，这种问题不能再次出现，必须完全掐灭。」
#    所以部署权交给测试结果，不交给人的记忆。

set -e
cd "$(dirname "$0")"

DST=/home/ubuntu/jietuo/jietuo_dt_system
BAK=_bak_$(date +%Y%m%d_%H%M)

echo "============================================================"
echo " 0/6  本地重建 t.html"
echo "============================================================"
/usr/bin/python3 build_pages.py

echo
echo "============================================================"
echo " 1/6  🚦 跑卖出守卫回归测试（不过则中止部署）"
echo "============================================================"
if ! /usr/bin/python3 tests/test_sell_guard.py; then
  echo
  echo "🚫🚫🚫 守卫测试未通过，已中止部署。线上保持原样。 🚫🚫🚫"
  exit 1
fi

echo
echo "============================================================"
echo " 2/6  本地全库自查（有没有卖点绕过闸门）"
echo "============================================================"
/usr/bin/python3 watch.py audit --fix || true

echo
echo "============================================================"
echo " 3/6  服务器备份"
echo "============================================================"
expect /tmp/jtssh.exp "cd $DST && mkdir -p $BAK/static $BAK/tests && cp watch.py server.py watch_monitor.py $BAK/ && cp static/index.html static/t.html $BAK/static/ && echo backup-ok:$BAK"

echo
echo "============================================================"
echo " 4/6  上传 7 个文件（经 /tmp 中转）"
echo "============================================================"
# 目录必须先建：scp 不会自动建父目录，建不了就直接失败，
# 而 expect 永远返回 0 —— 上一版就是这里漏了，测试没跑却照样部署了。
expect /tmp/jtssh.exp "mkdir -p $DST/tests"
cp watch.py server.py watch_monitor.py /tmp/
cp static/index.html static/t.html /tmp/
cp tests/test_sell_guard.py /tmp/
cp guard_check.sh /tmp/
expect /tmp/jtscp_up.exp /tmp/watch.py       $DST/watch.py
expect /tmp/jtscp_up.exp /tmp/server.py      $DST/server.py
expect /tmp/jtscp_up.exp /tmp/watch_monitor.py $DST/watch_monitor.py
expect /tmp/jtscp_up.exp /tmp/index.html     $DST/static/index.html
expect /tmp/jtscp_up.exp /tmp/t.html         $DST/static/t.html
expect /tmp/jtscp_up.exp /tmp/test_sell_guard.py $DST/tests/test_sell_guard.py
expect /tmp/jtscp_up.exp /tmp/guard_check.sh $DST/guard_check.sh
expect /tmp/jtssh.exp "cd $DST && chmod +x guard_check.sh && echo chmod-ok"

echo
echo "============================================================"
echo " 5/6  线上先跑守卫测试 → 必须看到 GUARD_PASS 才重启"
echo "============================================================"
# expect 不管远端返回什么都退 0，所以不看退出码，只认明确的通过标记。
OUT=$(expect /tmp/jtssh.exp \
  "cd $DST && (python3 tests/test_sell_guard.py && echo GUARD_PASS) || echo GUARD_FAIL" 2>&1)
echo "$OUT" | tail -8
if ! echo "$OUT" | grep -q "GUARD_PASS"; then
  echo "🚫 线上守卫测试未通过（或没跑起来）—— 立即回滚到 $BAK"
  expect /tmp/jtssh.exp "cd $DST && cp $BAK/watch.py $BAK/server.py $BAK/watch_monitor.py . && cp $BAK/static/index.html $BAK/static/t.html static/ && bash restart_all.sh"
  exit 1
fi

expect /tmp/jtssh.exp "cd $DST && bash restart_all.sh"
expect /tmp/jtssh.exp "pkill -f 'watch_monitor[.]py run' || true"
expect /tmp/jtssh.exp "cd $DST && bash monitor_keepalive.sh ; sleep 3 ; pgrep -af watch_monitor.py | grep -v pgrep | head -2"

echo
echo "============================================================"
echo " 6/6  公网校验 + 线上全库自查"
echo "============================================================"
sleep 3
for p in "" "t.html" "guide_t.html"; do
  curl -s -o /dev/null -w "线上 /jietuo/$p → %{http_code}\n" -m 20 "https://saidao.yanming.site/jietuo/$p"
done
curl -s -m 20 https://saidao.yanming.site/jietuo/index.html -o /tmp/up_index.html
curl -s -m 20 https://saidao.yanming.site/jietuo/t.html     -o /tmp/up_t.html
echo "-- 线上 vs 本地 md5 --"
echo "index : $(md5 -q /tmp/up_index.html)  vs  $(md5 -q static/index.html)"
echo "t     : $(md5 -q /tmp/up_t.html)  vs  $(md5 -q static/t.html)"
echo "-- 线上全库自查（必须 0 违规）--"
expect /tmp/jtssh.exp "cd $DST && python3 watch.py audit --fix" 2>&1 | tail -4
echo "-- 引擎内核哈希（应仍为 fbf29dbf…）--"
/usr/bin/python3 -c "import hashlib;print('engine', hashlib.sha256(open('engine/signal_engine.py','rb').read()).hexdigest()[:8])"

echo
echo "✅ 部署完成。改动前的版本在服务器 $BAK 。"
