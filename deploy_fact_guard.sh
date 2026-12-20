#!/usr/bin/env bash
# 文案事实闸门（factguard）· 一键部署（2026-11-11 夜）
# 用法：bash jietuo_dt_system/deploy_fact_guard.sh
#
# 🚨 起因：兴森科技 002436 已连续 3 日站上 MA5、高出 8%，卡片写「还在 5 日线之下 /
#    下跌通道」。学员照这句话会做反方向动作 —— 致命误判。用户原话：
#    「这种问题是致命性的，会给学员带来非常致命的误判，所以你必须规避这个问题，不能再犯。」
#
# 🚨 所以这个脚本的第 1 步和第 5 步都是「跑事实自检」，任何一步不过就中止 / 回滚，
#    一个字节都不上线。部署权交给测试结果，不交给人的记忆。

set -e
cd "$(dirname "$0")"

DST=/home/ubuntu/jietuo/jietuo_dt_system
BAK=_bak_$(date +%Y%m%d_%H%M)

echo "============================================================"
echo " 0/7  语法检查"
echo "============================================================"
/usr/bin/python3 -m py_compile factguard.py watch.py watch_monitor.py fact_selfcheck.py
echo "py_compile ok"

echo
echo "============================================================"
echo " 1/7  🚦 本地事实自检（全分支随机行情，净化后必须 0 违例）"
echo "============================================================"
if ! /usr/bin/python3 fact_selfcheck.py -n 1500; then
  echo
  echo "🚫🚫🚫 事实自检未通过，已中止部署。线上保持原样。 🚫🚫🚫"
  exit 1
fi

echo
echo "============================================================"
echo " 2/7  🚦 回归测试：闸门 + 趋势读数 + 卖出守卫"
echo "============================================================"
for t in tests/test_fact_guard.py tests/test_trend_read.py tests/test_sell_guard.py; do
  if ! /usr/bin/python3 $t; then
    echo
    echo "🚫🚫🚫 $t 未通过，已中止部署。线上保持原样。 🚫🚫🚫"
    exit 1
  fi
done

echo
echo "============================================================"
echo " 3/7  服务器备份"
echo "============================================================"
expect /tmp/jtssh.exp "cd $DST && mkdir -p $BAK/tests && cp watch.py watch_monitor.py $BAK/ && cp tests/*.py $BAK/tests/ && echo backup-ok:$BAK"

echo
echo "============================================================"
echo " 4/7  上传 6 个文件（经 /tmp 中转）"
echo "============================================================"
expect /tmp/jtssh.exp "mkdir -p $DST/tests"
cp factguard.py fact_selfcheck.py diag_fact_violations.py watch.py watch_monitor.py /tmp/
cp tests/test_fact_guard.py /tmp/
expect /tmp/jtscp_up.exp /tmp/factguard.py         $DST/factguard.py
expect /tmp/jtscp_up.exp /tmp/fact_selfcheck.py    $DST/fact_selfcheck.py
expect /tmp/jtscp_up.exp /tmp/diag_fact_violations.py $DST/diag_fact_violations.py
expect /tmp/jtscp_up.exp /tmp/watch.py             $DST/watch.py
expect /tmp/jtscp_up.exp /tmp/watch_monitor.py     $DST/watch_monitor.py
expect /tmp/jtscp_up.exp /tmp/test_fact_guard.py   $DST/tests/test_fact_guard.py

echo
echo "============================================================"
echo " 5/7  线上先跑事实自检 → 必须看到 FACT_PASS 才重启"
echo "============================================================"
# expect 不管远端返回什么都退 0，所以不看退出码，只认明确的通过标记。
OUT=$(expect /tmp/jtssh.exp \
  "cd $DST && (python3 fact_selfcheck.py -n 400 && python3 tests/test_fact_guard.py >/dev/null && echo FACT_PASS) || echo FACT_FAIL" 2>&1)
echo "$OUT" | tail -8
if ! echo "$OUT" | grep -q "FACT_PASS"; then
  echo "🚫 线上事实自检未通过 —— 立即回滚"
  expect /tmp/jtssh.exp "cd $DST && cp $BAK/watch.py $BAK/watch_monitor.py . && rm -f factguard.py fact_selfcheck.py && bash restart_all.sh"
  exit 1
fi

echo
echo "============================================================"
echo " 6/7  重启（只准 restart_all.sh）+ 进程检查"
echo "============================================================"
expect /tmp/jtssh.exp "cd $DST && bash restart_all.sh"
expect /tmp/jtssh.exp "pkill -f 'watch_monitor[.]py run' || true"
expect /tmp/jtssh.exp "cd $DST && bash monitor_keepalive.sh ; sleep 3 ; pgrep -af watch_monitor.py | grep -v pgrep | head -2"
expect /tmp/jtssh.exp "ss -lntp | grep 8905 || echo NO_8905"

echo
echo "============================================================"
echo " 7/7  公网校验 + 内核哈希"
echo "============================================================"
sleep 3
for p in "" "t.html" "guide_t.html"; do
  curl -s -o /dev/null -w "线上 /jietuo/$p → %{http_code}\n" -m 20 "https://saidao.yanming.site/jietuo/$p"
done
echo "-- 线上文件在位 --"
expect /tmp/jtssh.exp "cd $DST && ls -l factguard.py fact_selfcheck.py | awk '{print \$5, \$9}'"
echo "-- 引擎内核哈希（必须仍为 fbf29dbf…）--"
/usr/bin/python3 -c "import hashlib;print('engine signal_engine', hashlib.sha256(open('engine/signal_engine.py','rb').read()).hexdigest()[:8])"
expect /tmp/jtssh.exp "cd $DST && python3 -c \"import hashlib;print('online signal_engine', hashlib.sha256(open('engine/signal_engine.py','rb').read()).hexdigest()[:8])\"" 2>&1 | tail -2

echo
echo "✅ 部署完成。改动前的版本在服务器 $BAK 。"
echo "   监控点：safety.log 里 tag=FACT_VIOLATION 的行 = 闸门拦下的错话（应长期为 0）。"
