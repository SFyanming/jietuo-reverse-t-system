# -*- coding: utf-8 -*-
"""fact_selfcheck.py — 事实闸门自检（离线，零网络）

跑法：
    /usr/bin/python3 fact_selfcheck.py            # 默认 3000 组随机行情
    /usr/bin/python3 fact_selfcheck.py -n 5000 -v # 看违例明细

做两件事：
 1. **找文案真错**：对随机行情组合跑原始 trend_of / situation_guide，
    逐条审计，把「文案说的和数值不符」的样例打出来 —— 这是给人修的清单。
 2. **防闸门失灵 / 误伤**：同一批数据过 guard_*，要求净化后剩余违例 = 0
    （闸门必须兜住），并统计降级率（过高说明闸门在乱杀，正常文案被吃掉）。

退出码：净化后仍有违例 → 1（CI / 上线前必须为 0）。
"""
from __future__ import annotations

import random
import sys

import factguard as FG
import watch


def make_it(p, m5, m10, m20, slope, hi, lo, cost, pnl, mode="jietuo",
            premise=True, vol=True, hit=False):
    return {
        "code": "TEST", "name": "自检", "price": p, "ma5": m5, "ma10": m10,
        "ma20d": m20, "ma5_slope": slope, "hi20": hi, "lo20": lo,
        "mode": mode, "cost": cost, "cost_pnl": pnl, "premise_ok": premise,
        "vol_ok": vol, "hit": hit, "t_signals": {}, "tlog": [],
    }


def gen(rng):
    """造一组自洽的行情：先定三条均线，再让价格落在任意位置。"""
    base = rng.uniform(3, 120)
    shape = rng.choice(["bear", "bull", "mixed", "tight", "flat"])
    d = lambda k: base * rng.uniform(-k, k)
    if shape == "bear":
        m5, m10, m20 = base, base * rng.uniform(1.005, 1.06), base * rng.uniform(1.07, 1.15)
    elif shape == "bull":
        m5, m10, m20 = base, base * rng.uniform(0.95, 0.995), base * rng.uniform(0.86, 0.93)
    elif shape == "tight":
        m5, m10, m20 = base, base * rng.uniform(0.99, 1.01), base * rng.uniform(0.98, 1.02)
    elif shape == "flat":
        m5 = m10 = m20 = base
    else:
        m5, m10, m20 = base, base * rng.uniform(0.96, 1.04), base * rng.uniform(0.94, 1.06)
    p = base * rng.uniform(0.82, 1.22)          # 现价可以离得很远，专门压边界
    slope = rng.choice([-0.5, -0.12, -0.01, 0.0, 0.01, 0.12, 0.5]) * base * 0.01
    hi = max(p, m20) * rng.uniform(1.0, 1.12)
    lo = min(p, m20) * rng.uniform(0.88, 1.0)
    cost = p * rng.uniform(0.75, 1.3)
    pnl = (p / cost - 1) * 100
    mode = rng.choice(["jietuo", "profit"])
    return make_it(round(p, 2), round(m5, 2), round(m10, 2), round(m20, 2),
                   round(slope, 3), round(hi, 2), round(lo, 2),
                   round(cost, 2), round(pnl, 2), mode, rng.random() > 0.3,
                   rng.random() > 0.4, rng.random() > 0.8)


def audit_guide(g, it, where):
    P = FG._pxmap((g.get("trend") or {}).get("px"), it)
    bad = []
    tr = g.get("trend") or {}
    bad += FG.check_trend(tr, P)
    bad += FG.check_text((g.get("pos") or {}).get("text") or "", P, where + ".pos")
    act = g.get("act") or {}
    bad += FG.check_text(act.get("head") or "", P, where + ".head")
    for x in act.get("items") or []:
        bad += FG.check_text(x, P, where + ".items")
    for x in g.get("watch") or []:
        bad += FG.check_text(x, P, where + ".watch")
    return bad


def main(argv):
    n = 3000
    verbose = "-v" in argv
    if "-n" in argv:
        n = int(argv[argv.index("-n") + 1])
    rng = random.Random(20261111)

    raw_bad, guarded_bad, degraded = [], [], 0
    for i in range(n):
        it = gen(rng)
        raw = watch.situation_guide(it, [])
        rb = audit_guide(raw, it, "guide")
        if rb:
            raw_bad.append((it, rb))
        FG.reset()
        g = FG.guard_guide(raw, it)
        gb = audit_guide(g, it, "guide")
        if gb:
            guarded_bad.append((it, gb))
        # 降级判定：head 或 trend 被换掉
        if (g.get("act") or {}).get("head") != (raw.get("act") or {}).get("head") \
                or (g.get("trend") or {}).get("label") != (raw.get("trend") or {}).get("label"):
            degraded += 1

    print("=" * 66)
    print("样本 %d 组随机行情" % n)
    print("① 原文案自带违例：%d 组（%.1f%%）" % (len(raw_bad), 100.0 * len(raw_bad) / n))
    print("② 过闸门后残留违例：%d 组  ← 必须为 0" % len(guarded_bad))
    print("③ 被降级的比例：%d 组（%.1f%%）  ← 太高说明闸门在乱杀" % (degraded, 100.0 * degraded / n))
    print("=" * 66)

    if raw_bad:
        print("\n【原文案违例样例（前 8 组）】")
        for it, bad in raw_bad[:8]:
            print("  price %.2f ma5 %.2f ma10 %.2f ma20 %.2f slope %+.3f"
                  % (it["price"], it["ma5"], it["ma10"], it["ma20d"], it["ma5_slope"]))
            for b in bad[:3]:
                print("    - [%s] %s" % (b["rule"], b["detail"]))
            if verbose:
                print("    label:", (watch.trend_of(it) or {}).get("label"))

    if guarded_bad:
        print("\n【闸门没兜住（必须修）】")
        for it, bad in guarded_bad[:5]:
            print("  price %.2f ma5 %.2f" % (it["price"], it["ma5"]))
            for b in bad[:3]:
                print("    - [%s] %s" % (b["rule"], b["detail"]))
        print("\n❌ 失败：闸门漏检 %d 组" % len(guarded_bad))
        return 1

    print("\n✅ 闸门全部兜住（净化后违例 = 0）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
