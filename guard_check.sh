#!/usr/bin/env bash
# 卖出守卫 · 开盘前体检（每个交易日 09:15 由 cron 调用）
#
# 为什么要有这个：盘中发现问题是「已经推给学员了」。
# 这个脚本在开盘前 15 分钟把守卫测试跑一遍 —— 代码被人改坏、依赖变了、数据源字段改名了，
# 都会在这里先暴露，而不是等学员照着错信号下完单。
#
# 通过 → 只写一行 PASS 到日志；不通过 → 微信预警给老师，并且**不静默**。
cd "$(dirname "$0")" || exit 1

# 解释器必须带 pandas：本机 `python3` 可能是托管的 3.13（无 numpy/pandas），
# 那样测试会直接 ImportError —— 这是「测试没跑起来」，绝不能当成通过。
PY=/usr/bin/python3
"$PY" -c "import pandas" 2>/dev/null || PY=python3

LOG="guard_$(date +%Y%m%d).log"
OUT=/tmp/guard_premarket.log

if "$PY" tests/test_sell_guard.py > "$OUT" 2>&1; then
    echo "$(date '+%F %T') PASS $(grep -c '✓' "$OUT") 项" >> "$LOG"
    exit 0
fi

echo "$(date '+%F %T') FAIL" >> "$LOG"
tail -40 "$OUT" >> "$LOG"

"$PY" - "$OUT" <<'PY'
import sys, html
import watch_monitor as wm

detail = open(sys.argv[1], encoding="utf-8").read()[-1500:]
body = ("<b>卖出守卫测试没通过，今天开盘前必须先修。</b><br><br>"
        "这意味着系统当前可能给出<b>不该给的减仓提示</b>（比如水下喊减、开盘噪声当信号）。<br>"
        "在修复之前，<b>不要让学员按系统的减仓动作操作</b>。<br><br>"
        "<pre style='white-space:pre-wrap;font-size:12px'>%s</pre>"
        % html.escape(detail))
ok = wm.pushplus(wm.get_token(), "🚨 卖出守卫自检失败 · 今日开盘前需处理", body)
print("alert pushed" if ok else "alert push failed")
PY
exit 1
