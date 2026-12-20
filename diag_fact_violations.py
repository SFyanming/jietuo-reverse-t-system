# -*- coding: utf-8 -*-
"""diag_fact_violations.py — 文案事实闸门拦截记录分析（只读，不改任何文件）

用途：
    safety.log 里 tag=FACT_VIOLATION 的行 = 闸门拦下的「文案与真实行情对不上」。
    这些行必须看，因为：
      · 有记录  → 说明文案真的写错了（闸门救了一次，学员看到的是降级句）
      · 记录暴涨 → 说明某类分支系统性写错，要回去改文案，别让闸门天天兜
      · 记录为 0 → 说明当前文案在真实数据下是干净的

跑法：
    /usr/bin/python3 diag_fact_violations.py             # 默认看最近 30 条
    /usr/bin/python3 diag_fact_violations.py -n 100
    /usr/bin/python3 diag_fact_violations.py --since 2026-11-11
"""
from __future__ import annotations

import collections
import os
import re
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(BASE, "safety.log")

RULES = ("stale_price", "stale_line", "side_wrong", "pct_wrong", "near_wrong",
         "slope_wrong", "order_wrong", "phantom_line", "self_contradict",
         "concl_wrong")
RULE_RE = re.compile(r"\b(%s)\b" % "|".join(RULES))


def main(argv):
    n = 30
    since = ""
    if "-n" in argv:
        n = int(argv[argv.index("-n") + 1])
    if "--since" in argv:
        since = argv[argv.index("--since") + 1]

    if not os.path.isfile(LOG):
        print("没有 safety.log（本项目还没有任何安全事件）")
        return 0

    rows = []
    with open(LOG, encoding="utf-8", errors="replace") as f:
        for ln in f:
            if "FACT_VIOLATION" not in ln:
                continue
            if since and ln[:10] < since:
                continue
            rows.append(ln.rstrip("\n"))

    print("=" * 70)
    print("FACT_VIOLATION 记录：%d 条" % len(rows))
    print("=" * 70)
    if not rows:
        print("✅ 没有拦截记录 —— 当前文案在真实数据下与行情一致。")
        return 0

    by_day = collections.Counter(r[:13] for r in rows)
    print("\n按小时分布（最近 10 个时段）：")
    for h, c in sorted(by_day.items())[-10:]:
        print("  %s  %4d 条  %s" % (h, c, "#" * min(40, c)))

    rules = collections.Counter()
    for r in rows:
        for m in RULE_RE.finditer(r):
            rules[m.group(1)] += 1
    print("\n规则分布：")
    for k, c in rules.most_common():
        print("  %-16s %4d" % (k, c))

    print("\n最近 %d 条：" % min(n, len(rows)))
    for r in rows[-n:]:
        print("  " + r[:240])

    print("\n处理建议：")
    print("  · side_wrong / pct_wrong / near_wrong 多 → 位置类文案写死了，改成按真实距离拼")
    print("  · stale_line / stale_price 多         → 文案拿了旧的数值，检查是不是复用了上次扫描的 it")
    print("  · concl_wrong 多                       → 趋势判据分支顺序有问题（002436 那类）")
    print("  · 零记录                               → 文案干净，闸门只是保险")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
