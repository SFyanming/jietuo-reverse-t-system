#!/usr/bin/env bash
# 盯盘区 / 观察区（两区分开 + 编号 + 状态与等待信号）· 一键部署（2026-11-11 夜）
# 用法：bash jietuo_dt_system/deploy_zone_split.sh
#
# 🚨 用户要求（原话）：「适合做 T 就帮它盯 T 点；不适合做 T / 很难解套 / 下跌通道，
#    就不盯 T 点。两个区域明显分开、每只编号，每只都写清当下状态 + 下一步等什么信号。」
#
# 这个脚本的规矩与 factguard 那次一样：**部署权交给测试结果**——
#   第 1、2 步本地跑全套回归，不过就中止，一个字节都不传；
#   第 5 步线上再跑一次，不过就自动回滚。
#
# 分区是呈现层改动（watch.py 的 t_plan），引擎内核一字未动，第 7 步会打哈希核对。

set -e
cd "$(dirname "$0")"

DST=/home/ubuntu/jietuo/jietuo_dt_system
BAK=_bak_$(date +%Y%m%d_%H%M)

echo "============================================================"
echo " 0/8  语法检查"
echo "============================================================"
/usr/bin/python3 -m py_compile watch.py factguard.py watch_monitor.py
/usr/bin/python3 build_pages.py
echo "py_compile ok · t.html 已与母版同步"

echo
echo "============================================================"
echo " 1/8  🚦 本地事实自检（全分支随机行情，净化后必须 0 违例）"
echo "============================================================"
if ! /usr/bin/python3 fact_selfcheck.py -n 1500; then
  echo
  echo "🚫🚫🚫 事实自检未通过，已中止部署。线上保持原样。 🚫🚫🚫"
  exit 1
fi

echo
echo "============================================================"
echo " 2/8  🚦 回归测试：分区 + 趋势读数 + 卖出守卫 + 事实闸门"
echo "============================================================"
for t in tests/test_zone_split.py tests/test_trend_read.py tests/test_sell_guard.py tests/test_fact_guard.py; do
  if ! /usr/bin/python3 $t; then
    echo
    echo "🚫🚫🚫 $t 未通过，已中止部署。线上保持原样。 🚫🚫🚫"
    exit 1
  fi
done

echo
echo "============================================================"
echo " 3/8  服务器备份（含两个静态页）"
echo "============================================================"
expect /tmp/jtssh.exp "cd $DST && mkdir -p $BAK/tests $BAK/static && cp watch.py factguard.py $BAK/ && cp static/index.html static/t.html $BAK/static/ && cp tests/*.py $BAK/tests/ && echo backup-ok:$BAK"

echo
echo "============================================================"
echo " 4/8  上传 5 个文件（经 /tmp 中转）"
echo "============================================================"
expect /tmp/jtssh.exp "mkdir -p $DST/tests"
cp watch.py factguard.py /tmp/
cp tests/test_zone_split.py /tmp/tzs.py
cp static/index.html /tmp/idx.html
cp static/t.html /tmp/thtml.html
expect /tmp/jtscp_up.exp /tmp/watch.py         $DST/watch.py
expect /tmp/jtscp_up.exp /tmp/factguard.py     $DST/factguard.py
expect /tmp/jtscp_up.exp /tmp/tzs.py           $DST/tests/test_zone_split.py
expect /tmp/jtscp_up.exp /tmp/idx.html         $DST/static/index.html
expect /tmp/jtscp_up.exp /tmp/thtml.html       $DST/static/t.html

echo
echo "============================================================"
echo " 5/8  线上先跑分区测试 + 真实池子分区读数 → 必须看到 ZONE_PASS"
echo "============================================================"
OUT=$(expect /tmp/jtssh.exp \
  "cd $DST && (python3 tests/test_zone_split.py && python3 -c \"
import watch
st=watch.state('legacy','jietuo')
print('ZONE_STAT watch=%s observe=%s' % (st['zone_watch'], st['zone_observe']))
for x in st['items']:
    p=x['plan']; print('  [%s#%s] %s %s | %s' % (p['zone'],p['no'],x['code'],x['name'],p['tag']))
\" && echo ZONE_PASS) || echo ZONE_FAIL" 2>&1)
echo "$OUT" | tail -12
if ! echo "$OUT" | grep -q "ZONE_PASS"; then
  echo "🚫 线上分区测试未通过 —— 立即回滚"
  expect /tmp/jtssh.exp "cd $DST && cp $BAK/watch.py $BAK/factguard.py . && cp $BAK/static/index.html $BAK/static/t.html static/ && bash restart_all.sh"
  exit 1
fi

echo
echo "============================================================"
echo " 6/8  重启（只准 restart_all.sh）+ 进程检查"
echo "============================================================"
expect /tmp/jtssh.exp "cd $DST && bash restart_all.sh"
expect /tmp/jtssh.exp "pkill -f 'watch_monitor[.]py run' || true"
expect /tmp/jtssh.exp "cd $DST && bash monitor_keepalive.sh ; sleep 3 ; pgrep -af watch_monitor.py | grep -v pgrep | head -2"
expect /tmp/jtssh.exp "ss -lntp | grep 8905 || echo NO_8905"

echo
echo "============================================================"
echo " 7/8  公网校验 + 内核哈希 + 线上无分区泄漏"
echo "============================================================"
sleep 3
for p in "" "t.html" "guide_t.html"; do
  curl -s -o /dev/null -w "线上 /jietuo/$p → %{http_code}\n" -m 20 "https://saidao.yanming.site/jietuo/$p"
done
curl -s -m 25 -o /tmp/zone_api.json -w "api/watch/list → %{http_code}\n" \
  "https://saidao.yanming.site/jietuo/api/watch/list?uid=legacy&mode=jietuo"
/usr/bin/python3 - <<'PY'
import json
d = json.load(open('/tmp/zone_api.json', encoding='utf-8'))
its = d.get('items') or []
print("接口返回 %d 只 · 盯盘 %s / 观察 %s" % (len(its), d.get('zone_watch'), d.get('zone_observe')))
for x in its[:6]:
    p = x.get('plan') or {}
    print("  [%s#%s] %s %s | %s" % (p.get('zone'), p.get('no'), x.get('code'),
                                    x.get('name'), p.get('tag')))
PY
echo "-- 引擎内核哈希（必须仍为 fbf29dbf…）--"
/usr/bin/python3 -c "import hashlib;print('engine signal_engine', hashlib.sha256(open('engine/signal_engine.py','rb').read()).hexdigest()[:8])"
expect /tmp/jtssh.exp "cd $DST && python3 -c \"import hashlib;print('online signal_engine', hashlib.sha256(open('engine/signal_engine.py','rb').read()).hexdigest()[:8])\"" 2>&1 | tail -2
echo "-- 线上安全日志（ZONE_LEAK 应为 0 行）--"
expect /tmp/jtssh.exp "cd $DST && (grep -c ZONE_LEAK safety.log || true)" 2>&1 | tail -2

echo
echo "============================================================"
echo " 8/8  完成"
echo "============================================================"
echo "✅ 部署完成。改动前的版本在服务器 $BAK 。"
echo "   盯盘区 = 今天就有 T 点（现在减 / 可以接回 / 已减等接回 / 三关全过待减仓 / 反抽已到）"
echo "   观察区 = 今天不动手（水下等反抽 / 下跌通道 / 横盘中间 / 波动太小 / 数据没到）"
echo "   红线：有活卖出信号绝不许进观察区（tests/test_zone_split.py + safety.log 的 ZONE_LEAK 双保险）"
