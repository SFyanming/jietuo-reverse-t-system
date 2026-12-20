# -*- coding: utf-8 -*-
"""趋势定性 + 动作文案 · 回归测试（零网络依赖，部署前必跑）

背景（2026-11-11 用户质问兴森科技 002436）：
    收盘 29.72、MA5 27.51、MA10 27.88、MA20 31.15，已连续 3 个交易日站上 MA5，
    MA5 由 27.17 上翘到 27.51，今天放量 +7.72% 站上 MA10 —— 系统却写：

        弱势反抽（下跌通道里的反弹）
        现价 29.72 刚回到 MA5（27.51）上方……
        不要现在追着卖——等它反抽到 MA5 / 今日均价附近再减

    两个硬伤：
    ① 定性错：只要 MA5<MA10 就判「弱势反抽」，**完全不看 MA5 方向**，
       价格站多高都一个说法（27.60 / 28.50 / 29.72 输出完全相同）；
    ② 方向反：「等反抽到 MA5 附近再减」在现价高出 MA5 8% 时，等于要它先跌 7.4% 才减。
       反T是「反弹里先减」，反抽都已经走完了还让人等反抽 —— 这是会让学员错过减仓位的错话。

本测试钉死两件事：**定性要跟着均线方向走**、**动作价要说当前位置，不能写死均线**。

跑法：
    /usr/bin/python3 tests/test_trend_read.py

任何一条 FAIL → 退出码 1。
"""
import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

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
    """去掉 HTML 标签，只留学员看到的字。"""
    return re.sub(r"<[^>]+>", "", str(s or ""))


def item(price, ma5, ma10, ma20, slope, **kw):
    """构造一只票的 it（只给 trend_of / situation_guide 需要的字段）。"""
    d = {"price": price, "cost": 33.01, "cost_pnl": -9.97, "cost_px_gap": -3.29,
         "mode": "jietuo", "ma5": ma5, "ma10": ma10, "ma20d": ma20,
         "ma5_slope": slope, "hi20": kw.pop("hi20", 37.58), "lo20": kw.pop("lo20", 24.38),
         "vol_ok": True, "premise_ok": True, "t_signals": {}, "gates": {"passed": 1},
         "tlog": []}
    d.update(kw)
    return d


# 2026-11-11 兴森科技 002436 收盘后的真实数值（前复权）
XS = dict(price=29.72, ma5=27.51, ma10=27.88, ma20=31.15, slope=0.348)


def sec(t):
    print("\n" + t)


def test_xingsen_real():
    sec("1. 兴森科技 002436 真实场景：已站上 MA5 + MA5 上翘 → 必须是「反弹修复中」")
    it = item(**XS)
    tr = watch.trend_of(it)
    check(tr["key"] == "up", "趋势 key == up（不再是 down）", "实际 %s" % tr["key"])
    check(tr["label"] == "反弹修复中", "标签 == 反弹修复中", "实际 %s" % tr["label"])
    why = txt(tr["why"])
    check("刚回到" not in why, "不再说「刚回到 MA5 上方」（已高出 8%）", why)
    check("8.0%" in why or "8.1%" in why, "why 里写出真实距离 8.0%", why)
    check("站上 MA10" in why, "why 里说明已站上 MA10", why)
    check("MA20" in why and "不" in why, "why 里交代 MA20 还压着、不当反转", why)
    check("上翘" in why, "why 里说明 MA5 在上翘", why)


def test_weak_rebound_still_down():
    sec("2. 真·弱势反抽（价刚摸上 MA5、MA5 仍在下弯）→ 仍必须是 down")
    # 价 27.60 站上 MA5 27.51，但 MA5 还在下行
    it = item(27.60, 27.51, 27.88, 31.15, -0.12)
    tr = watch.trend_of(it)
    check(tr["key"] == "down", "趋势 key == down", "实际 %s" % tr["key"])
    check("弱势反抽" in tr["label"], "标签含「弱势反抽」", tr["label"])
    why = txt(tr["why"])
    check("往下弯" in why, "why 里点明 MA5 还在下弯", why)
    check("刚回到" not in why, "距 MA5 仅 0.3% 时不用「刚回到」这种说法也不该出现错值", why)


def test_price_below_ma5():
    sec("3. 价格压在 MA5 下方 → 下跌通道（原有分支不受影响）")
    it = item(26.00, 27.51, 27.88, 31.15, -0.3)
    tr = watch.trend_of(it)
    check(tr["key"] == "down", "key == down", tr["key"])
    check("下跌通道" in tr["label"], "标签含「下跌通道」", tr["label"])


def test_upward_but_far_from_ma10():
    sec("4. MA5 上翘但价格还没站上 MA10、且离 MA5 很近 → 仍按弱势反抽（不夸大成修复）")
    it = item(27.80, 27.60, 28.90, 31.50, 0.05)
    tr = watch.trend_of(it)
    check(tr["key"] == "down", "key == down（修复证据还不够）", "%s / %s" % (tr["key"], tr["label"]))
    check("弱势反抽" in tr["label"], "标签为弱势反抽", tr["label"])


def test_down_branch_action_price():
    sec("5. down 分支：现价已高出 MA5 8% → 不能说「等它反抽到 MA5 附近再减」")
    # slope<0 但价格远离 MA5：真实存在（MA5 下弯、价格跳空拉起）
    it = item(30.00, 27.40, 27.90, 31.20, -0.05)
    g = watch.situation_guide(it)
    check(g["trend"]["key"] == "down", "前提成立：仍判 down", g["trend"]["key"])
    blob = txt(" ".join(g["act"]["items"]))
    check("反抽已经到了" in blob, "动作改为「反抽已经到了，就在这一档减」", blob[:120])
    check("等它反抽到 MA5" not in blob, "不再出现「等它反抽到 MA5 附近再减」", blob[:160])
    check("9.5%" in blob or "9.4%" in blob, "写出真实距离（30.00 vs 27.40 ≈ 9.5%）", blob[:160])
    head = txt(g["act"]["head"])
    check("反抽已经走出来" in head, "标题也改成「反抽已经走出来」", head)
    w = txt(" ".join(g["watch"]))
    check("站不回去就一直空着" not in w, "不再说「站不回去就一直空着」（已经站上去了）", w)
    check("守住 MA5" in w, "改成「守住 MA5，跌回下方才算失败」", w)


def test_down_branch_near_ma5():
    sec("6. down 分支：价格贴着 MA5 → 保留「等它反抽到 MA5 附近再减」")
    it = item(27.60, 27.51, 27.88, 31.15, -0.12)
    g = watch.situation_guide(it)
    blob = txt(" ".join(g["act"]["items"]))
    check("等它反抽到 MA5" in blob, "贴着 MA5 时仍说「等反抽到 MA5」", blob[:120])
    check("反抽已经到了" not in blob, "不说「反抽已经到了」", blob[:120])
    w = txt(" ".join(g["watch"]))
    check("站不回去就一直空着" in w, "价格在 MA5 下方附近时保留原文", w)


def test_up_branch_target():
    sec("7. up 分支：价格已站上 MA10 → 减仓目标必须往后挪，不能还写 MA10")
    it = item(**XS)
    g = watch.situation_guide(it)
    head = txt(g["act"]["head"])
    blob = txt(" ".join(g["act"]["items"]))
    check("MA20" in head, "标题给出 MA20 作为下一道减仓位", head)
    check("等反弹到 MA10" not in head + blob, "不再说「等反弹到 MA10 附近减」", head + " " + blob[:100])
    check("31.15" in blob, "给出 MA20 具体价 31.15", blob[:160])
    check("第二档" in blob, "提示再往上是第二档减仓位", blob[:200])


def test_up_branch_no_resistance():
    sec("8. up 分支：价格已站上 MA10/MA20/20日高点 → 如实说「上方无均线压制」")
    it = item(40.00, 36.00, 34.00, 32.00, 0.8, hi20=38.50)
    g = watch.situation_guide(it)
    blob = txt(" ".join(g["act"]["items"]))
    check("上方没有可参照的均线压力" in blob or "上方已无均线压制" in blob,
          "如实说明上方没有阻力可参照", blob[:160])
    check("越涨越减" in blob, "给出「越涨越减」而不是追高", blob[:200])


def test_range_why_position():
    sec("8·补. 兜底「震荡整理」：价格离 MA5 有 4.5%，不能再说「在 MA5 附近来回」")
    # 科翔股份 300903 线上实况：价 76.48 / MA5 73.18 / MA10 71.68 / MA20 76.00 / MA5 下弯
    it = item(76.48, 73.18, 71.68, 76.00, -0.20, hi20=82.0, lo20=68.0)
    tr = watch.trend_of(it)
    why = txt(tr["why"])
    check("附近来回" not in why, "不再说「在 MA5 附近来回」", why)
    check("4.5%" in why or "4.4%" in why, "why 里写出真实距离 4.5%", why)
    check("上方" in why, "方向说清是「上方」", why)


def test_no_regression_on_old_bugs():
    sec("9. 旧结论不回归：错的数据缺失也不能崩")
    for bad in ({"price": None}, {"ma5": None}, {"price": "abc"}):
        it = item(**XS)
        it.update(bad)
        try:
            watch.trend_of(it)
            watch.situation_guide(it)
            ok = True
        except Exception as e:  # noqa: BLE001
            ok = False
            print("    异常:", type(e).__name__, e)
        check(ok, "缺字段 %s 不抛异常" % list(bad)[0])


def main():
    print("=" * 66)
    print("趋势定性 / 动作文案 回归测试（2026-11-11 兴森科技 002436 事件）")
    print("=" * 66)
    for fn in (test_xingsen_real, test_weak_rebound_still_down, test_price_below_ma5,
               test_upward_but_far_from_ma10, test_down_branch_action_price,
               test_down_branch_near_ma5, test_up_branch_target,
               test_up_branch_no_resistance, test_range_why_position,
               test_no_regression_on_old_bugs):
        fn()
    print("\n" + "=" * 66)
    if FAILS:
        print("❌ %d / %d 项失败：" % (len(FAILS), CASES[0]))
        for f in FAILS:
            print("   -", f)
        return 1
    print("✅ 全部 %d 项通过" % CASES[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
