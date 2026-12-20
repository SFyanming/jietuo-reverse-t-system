# -*- coding: utf-8 -*-
"""文案事实闸门 · 回归测试（零网络，部署前必跑）

背景（2026-11-11）：
    兴森科技 002436 现价 29.72，已连续 3 日站上 MA5（27.51）、高出 8.03%，
    MA5 上翘、当日放量突破 MA10，卡片却写「还在 5 日线之下 / 下跌通道」；
    同日 300903 现价 76.48、MA5 73.18 差 4.5%，写成「在 MA5 附近来回」。
    这类错会让学员做反方向的动作 —— 致命误判，不许再犯。

本测试钉死三件事：
    ① 事故原文（事实对、结论错 / 事实都写错）必须被闸门抓住；
    ② 条件句（「反弹到 MA5 上方再减」）不能误伤；
    ③ 修好之后的正常文案，过闸门**不许被降级**（否则等于把系统说哑了）。

跑法：
    /usr/bin/python3 tests/test_fact_guard.py

任何一条 FAIL → 退出码 1。
"""
import os
import random
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import factguard as FG
import watch

FAILS = []
CASES = [0]


def check(cond, name, detail=""):
    CASES[0] += 1
    if cond:
        print("  ✓ %s" % name)
    else:
        print("  ✗ %s  %s" % (name, detail))
        FAILS.append("%s  %s" % (name, detail))


def txt(s):
    return re.sub(r"<[^>]+>", "", str(s or ""))


def item(price, ma5, ma10, ma20, slope, **kw):
    d = {"price": price, "cost": 33.01, "cost_pnl": -9.97, "cost_px_gap": -3.29,
         "mode": "jietuo", "ma5": ma5, "ma10": ma10, "ma20d": ma20,
         "ma5_slope": slope, "hi20": kw.pop("hi20", 37.58),
         "lo20": kw.pop("lo20", 24.38),
         "vol_ok": True, "premise_ok": True, "t_signals": {}, "tlog": []}
    d.update(kw)
    return d


# 兴森科技 002436 的真实收盘数据（2026-11-11）
XSKJ = dict(price=29.72, ma5=27.51, ma10=28.80, ma20=30.50,
            slope=0.34, hi20=31.20, lo20=25.90)
P_XSKJ = {"price": 29.72, "ma5": 27.51, "ma10": 28.80, "ma20": 30.50,
          "ma5_slope": 0.34, "hi20": 31.20, "lo20": 25.90}


def main():
    print("\n1. 事故原文必须被抓住：事实写错（说在 MA5 下方，实际高出 8%）")
    bad = FG.check_text("现价 29.72 压在 MA5（27.51）下方，MA5/MA10/MA20 依次向下，是空头排列。",
                        P_XSKJ)
    rules = {b["rule"] for b in bad}
    check("side_wrong" in rules, "识别出「方向说反了」", str(rules))
    check(any("8.03" in b["detail"] for b in bad), "把真实距离算出来给运维看",
          str([b["detail"] for b in bad]))

    print("\n2. 事故原文必须被抓住：事实对、结论错（这才是最阴的一种）")
    tr_wrong = {"key": "down", "label": "弱势反抽（下跌通道里的反弹）",
                "tone": "danger",
                "why": ("现价 29.72 站上 MA5（27.51）（高出 8.0%），但 MA5 刚走平、"
                        "MA5 27.51 / MA10 28.80 / MA20 30.50 仍是空头排列，"
                        "这是下跌通道里的反弹。"),
                "px": dict(P_XSKJ)}
    bad = FG.check_trend(tr_wrong, P_XSKJ)
    check(any(b["rule"] == "concl_wrong" for b in bad),
          "结论「下跌」与「站上 MA5 8% + MA5 上翘 + 站上 MA10」冲突", str(bad))
    fixed = FG.guard_trend(tr_wrong, None)
    check("下跌通道" not in fixed["label"], "降级后标题不再下错结论", fixed["label"])
    check("上方 8.0%" in fixed["why"], "降级句仍把真实位置讲清楚（信息不丢）", fixed["why"])
    check(FG.check_trend(fixed, P_XSKJ) == [], "降级后的文本自身零违例")

    print("\n3. 修好之后的正常结论，过闸门不许被降级")
    it = item(**XSKJ)
    tr_ok = watch.trend_of(it)
    check(tr_ok["key"] == "up", "002436 现在是「反弹修复中」", tr_ok["label"])
    kept = FG.guard_trend(tr_ok, it)
    check(kept["label"] == tr_ok["label"], "正常结论原样保留（没被误杀）",
          "%s -> %s" % (tr_ok["label"], kept["label"]))

    print("\n4. 四类「数字对不上」逐条抓")
    cases = [
        ("现价 28.10 站上 MA5（27.51）", "stale_price", "现价用了旧值"),
        ("现价 29.72 在 MA5（26.90）上方", "stale_line", "均线值用了旧值"),
        ("现价 29.72 站上 MA5（27.51）上方 3.0%", "pct_wrong", "距离百分比不对"),
        ("现价 29.72 已在 MA5（27.51）附近来回", "near_wrong", "差 8% 还说「附近」"),
        ("MA5 还在往下弯", "slope_wrong", "斜率方向说反"),
        ("MA5 / MA10 / MA20 依次向上，是多头排列", "order_wrong", "排列说反"),
        ("现价 29.72 站上 MA5，同时压在 MA5 下方", "self_contradict", "同段自相矛盾"),
    ]
    for text, rule, name in cases:
        r = {b["rule"] for b in FG.check_text(text, P_XSKJ)}
        check(rule in r, name, "%s -> %s" % (text, r))

    # MA5 往下走时，「正在上翘」就是错话，必须抓
    P_DOWN = dict(P_XSKJ)
    P_DOWN["ma5_slope"] = -0.30
    r = {b["rule"] for b in FG.check_text("MA5 正在上翘（+0.34）", P_DOWN)}
    check("slope_wrong" in r, "往下走却说「正在上翘」必须抓", str(r))

    print("\n5. 条件句 / 条件清单不能误伤（未来动作不是对当下的断言）")
    safe = [
        "接回之后反弹到 MA5（27.51）上方或前高附近，再减一档。",
        "接了不涨、又跌回 MA5 下方 → 把这一笔再减掉，不往下摊。",
        "等它反抽到 MA5 / 今日均价附近再减。",
        "跌破前低不接；缩量反弹不接。",
        "盯 MA5 27.51：站回上方且放量，这个接回点才算数。",
        "有效跌破下沿 25.90 → 性质变了，按下跌通道处理。",
    ]
    for t in safe:
        b = FG.check_text(t, P_XSKJ)
        check(not b, "不误判：%s" % t[:22], str(b))

    # 🚨 2026-11-11 首版实测误报 525 条：这句是「接回条件清单」，不是当下的方向陈述。
    #    误判会把整条接回条件从推送里删掉 —— 闸门自己制造了一次信息缺失。
    for t in ("① 站回 MA5（27.51）上方 ② MA5 上翘 ③ 放量",
              "① 站回 MA5（27.51）上方 ② MA5 上翘 ③ 放量（现价与减仓价差 3.2%）"):
        b = FG.check_text(t, P_DOWN)
        check(not b, "接回条件清单里的「MA5 上翘」不算断言：%s" % t[:18], str(b))

    print("\n6. guard_guide：违例条目被隐藏，并明确告诉学员「刷新后再看」")
    it2 = item(**XSKJ)
    g = watch.situation_guide(it2, [])
    g["act"]["head"] = "现价 29.72 压在 MA5（27.51）下方，先减一档。"
    g["act"]["items"] = ["现价 29.72 在 MA5（26.00）上方 —— 旧数据写的话。"]
    g["watch"] = ["盯 MA5 27.51：站回上方且放量。"]
    FG.reset()
    gg = FG.guard_guide(g, it2)
    check("压在 MA5" not in gg["act"]["head"], "错话标题被换掉", gg["act"]["head"])
    check(any("已自动隐藏" in txt(x) for x in gg["act"]["items"]),
          "违例正文被剔除并给出提示", str(gg["act"]["items"]))
    check(any("盯 MA5 27.51" in txt(x) for x in gg["watch"]),
          "合规的盯盘提示保留（不连坐）", str(gg["watch"]))
    check(FG.stats()["n"] > 0, "拦截计数被记录（线上可数）", str(FG.stats()))

    print("\n7. 幂等：净化过的再过一次不会有新违例")
    FG.reset()
    FG.guard_guide(gg, it2)
    check(FG.stats()["n"] == 0, "二次过闸门零违例", str(FG.stats()))

    print("\n8. 全分支随机行情：净化后必须零违例，且降级率不能高")
    rng = random.Random(20261111)
    residual, degraded, n = 0, 0, 400
    for _ in range(n):
        base = rng.uniform(3, 120)
        shape = rng.choice(["bear", "bull", "mixed", "tight", "flat"])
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
        p = base * rng.uniform(0.82, 1.22)
        slope = rng.choice([-0.5, -0.12, -0.01, 0.0, 0.01, 0.12, 0.5]) * base * 0.01
        ii = item(round(p, 2), round(m5, 2), round(m10, 2), round(m20, 2),
                  round(slope, 3),
                  hi20=round(max(p, m20) * 1.05, 2),
                  lo20=round(min(p, m20) * 0.95, 2),
                  cost=round(p * rng.uniform(0.75, 1.3), 2),
                  cost_pnl=round((p / (p * rng.uniform(0.75, 1.3)) - 1) * 100, 2),
                  mode=rng.choice(["jietuo", "profit"]))
        raw = watch.situation_guide(ii, [])
        FG.reset()
        g2 = FG.guard_guide(raw, ii)
        P = FG._pxmap((g2.get("trend") or {}).get("px"), ii)
        left = FG.check_trend(g2.get("trend") or {}, P)
        left += FG.check_text((g2.get("pos") or {}).get("text") or "", P, "pos")
        left += FG.check_text((g2.get("act") or {}).get("head") or "", P, "head")
        for x in (g2.get("act") or {}).get("items") or []:
            left += FG.check_text(x, P, "items")
        for x in g2.get("watch") or []:
            left += FG.check_text(x, P, "watch")
        if left:
            residual += 1
        if (g2.get("trend") or {}).get("label") != (raw.get("trend") or {}).get("label"):
            degraded += 1
    check(residual == 0, "%d 组随机行情净化后零残留违例" % n, "残留 %d 组" % residual)
    check(degraded <= n * 0.02, "降级率 ≤2%（闸门不在乱杀正常文案）",
          "降级 %d/%d" % (degraded, n))

    print("\n" + "=" * 66)
    if FAILS:
        print("❌ %d / %d 项失败" % (len(FAILS), CASES[0]))
        for f in FAILS:
            print("   -", f)
        return 1
    print("✅ 全部 %d 项通过" % CASES[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
