# -*- coding: utf-8 -*-
"""盯盘区 / 观察区 分区 · 回归测试（零网络依赖，部署前必跑）

背景（2026-11-11 用户要求）：
    搜索一只票，适合做 T 就进「盯盘区」帮他盯 T 点；不适合做 T / 做 T 很难解套 /
    下跌通道，就不盯 T 点，进「观察区」。两区明显分开、各自编号，每只票都要写清
    「当下状态 + 下一步等什么信号才能做 T」。

分区口径（这条测试把它钉死，以后谁改都得先过这里）：
    盯盘区 = 今天就有 T 点：活卖出信号 / 反抽已到 / 接回成立 / 已减等接回 / 三关全过待减仓
    观察区 = 今天没有可执行的点：闸门拦住（水下等反抽）/ 下跌通道 / 横盘中间 / 波动太小 / 数据没到

最要紧的一条红线：**有活的反T卖出信号，绝不许被分进观察区**。
    （卖出信号如果被藏进「观察区」，学员就看不到该减的那一档 —— 兴森科技那次的水下卖飞
      是从反方向犯的错，这一次不许从「看不见」这个方向再犯一次。）

跑法：
    /usr/bin/python3 tests/test_zone_split.py

任何一条 FAIL → 退出码 1。
"""
import copy
import os
import random
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import factguard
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


def row(**kw):
    """造一行池子数据（字段与 state() 的 row 一致）。"""
    it = {
        "code": "600000", "name": "测试股", "mode": "jietuo",
        "price": 10.00, "ma5": 10.20, "ma10": 10.60, "ma20d": 11.00,
        "hi20": 12.00, "lo20": 9.00, "ma5_slope": -0.10,
        "premise_ok": False, "vol_ok": False, "hit": False,
        "gates": {"g1": False, "g2": False, "g3": False, "passed": 0},
        "t_signals": {}, "tlog": [], "error": None,
    }
    it.update(kw)
    return it


def trend_of_row(it):
    return factguard.guard_trend(watch.trend_of(it), it)


def plan_of(it, guide=None):
    g = guide if guide is not None else {"trend": trend_of_row(it), "act": {"tone": "warn"}}
    return watch.t_plan(it, g)


def live_sell(**kw):
    ts = {"fan_sell": {"active": True, "triggers": ["反抽到末端"]}}
    ts.update(kw.pop("ts", {}))
    return row(t_signals=ts, **kw)


# ---------------------------------------------------------------- 1. 红线
def t_red_line():
    print("\n1. 红线：有活卖出信号，一定在盯盘区（任何趋势都不许藏）")
    combos = [
        ("下跌通道 + 破位", dict(price=8.80, ma5=10.20, ma10=10.60, ma20d=11.00,
                              ma5_slope=-0.30,
                              t_signals={"stop_loss": {"active": True}})),
        ("下跌通道 + 反抽末端", dict(price=9.60, ma5=9.70, ma10=10.60, ma20d=11.00,
                                ma5_slope=-0.30,
                                t_signals={"fan_sell": {"active": True}})),
        ("水下一大截", dict(price=7.20, ma5=8.00, ma10=9.00, ma20d=10.00,
                          ma5_slope=-0.5,
                          t_signals={"zheng_sell": {"active": True}})),
        ("横盘", dict(price=10.00, ma5=10.00, ma10=10.02, ma20d=10.01,
                    hi20=10.30, lo20=9.80, ma5_slope=0.0,
                    t_signals={"fan_sell": {"active": True}})),
        ("修复中", dict(price=11.00, ma5=10.20, ma10=10.60, ma20d=11.00,
                      ma5_slope=0.20,
                      t_signals={"fan_sell": {"active": True}})),
    ]
    for name, kw in combos:
        p = plan_of(row(**kw))
        check(p["zone"] == "watch", "在盯盘区：%s" % name, "%s/%s" % (p["zone"], p["key"]))
        check(bool(p["state"]["text"]) and bool(p["wait"]["text"]),
              "有状态句和等待句：%s" % name)

    # 卖出信号 + 闸门拦住 → 不是「藏」，而是明确说「现在不卖、等哪个价」
    it = row(price=9.28, ma5=9.33, ma10=9.80, ma20d=10.20, ma5_slope=-0.05,
             t_signals={"fan_sell": {"active": False},
                        "gate": {"blocked": True, "head": "⏳ 现在不是减仓时点：还在水下（9.28 < 昨收 9.30）",
                                 "wait_px": 9.34, "do": "等反抽到 9.34 上方再减一档。"}})
    p = plan_of(it)
    check(p["zone"] == "observe" and p["key"] == "gated",
          "闸门拦住 → 观察区（今天不动手）", "%s/%s" % (p["zone"], p["key"]))
    check("现在不卖" in p["tag"], "并且明确写「现在不卖」", p["tag"])
    check("9.34" in p["wait"]["text"], "等待句给出具体等哪个价", p["wait"]["text"])


# ---------------------------------------------------------------- 1c. 主跌波段 0.5 位
def t_half_retrace():
    """2026-11-16 回测（419 只 × 3114 段主跌波段）敲定的口径：

    反抽到主跌波段 0.5 位附近滞涨再减，接回率 89.5% / 卖飞率 64.2%，
    全面优于 +3% 基线（5.8%）与 MA20（63.1%）→ 写进观察区等待句。
    钉死四件事：
      ① 下跌通道 / 闸门拦住的观察区卡片要写 0.5 位（值必须是 summarize 算的真值）；
      ② 0.5 位已到过（低于现价）或与闸门等待价打架 → 不许写；
      ③ 数据里没有 half_retrace 字段 → 不许凭空写；
      ④ factguard：0.5 位数字写错 → 整句降级，绝不发出去。
    """
    print("\n1c. 主跌波段 0.5 位写进观察区等待句（值必须真、没数不许编）")
    factguard.reset()

    # ① 下跌通道（observe/down）+ 有效 0.5 位（离现价 ≤12%，够得着的下一站；
    #    2026-11-16 加距离上限：兴森科技 0.5 位离现价 50%，写了学员永远等不到）
    it = row(price=10.00, ma5=10.20, ma10=10.60, ma20d=11.00, ma5_slope=-0.10,
             half_retrace=10.80, wave_hi=13.5, wave_lo=8.1)
    p = plan_of(it)
    check(p["zone"] == "observe" and p["key"] == "down",
          "下跌通道 → 观察区", "%s/%s" % (p["zone"], p["key"]))
    check("0.5 位（10.80）" in p["wait"]["text"],
          "等待句写明 0.5 位与真实值", p["wait"]["text"])
    check("更稳的减仓区" in p["wait"]["text"], "写明「更稳的减仓区」定位")

    # ② 闸门拦住（observe/gated，水下）+ 有效 0.5 位 → 放在原因尾巴之后
    it2 = row(price=9.00, ma5=10.20, ma10=10.60, ma20d=11.00, ma5_slope=-0.10,
              half_retrace=10.00,
              t_signals={"gate": {"blocked": True, "phase": "underwater",
                                  "wait_px": 9.60,
                                  "head": "⏳ 现在不是减仓时点：还在水下（9.00 < 昨收 10.18）"}})
    p2 = plan_of(it2)
    check(p2["zone"] == "observe" and p2["key"] == "gated",
          "闸门拦住 → 观察区", "%s/%s" % (p2["zone"], p2["key"]))
    check("水下减＝卖在地板上" in p2["wait"]["text"]
          and "0.5 位（10.00）" in p2["wait"]["text"]
          and p2["wait"]["text"].index("水下减") < p2["wait"]["text"].index("0.5 位"),
          "0.5 位放在闸门原因之后（不打断因果）", p2["wait"]["text"])

    # ③ 0.5 位低于现价（已经到过）→ 不提
    it3 = row(price=10.00, ma5=10.20, ma10=10.60, ma20d=11.00, ma5_slope=-0.10,
              half_retrace=9.50, wave_hi=13.0, wave_lo=6.0)
    p3 = plan_of(it3)
    check("0.5 位" not in p3["wait"]["text"],
          "0.5 位已到过 → 不许再写「到那儿减」", p3["wait"]["text"])

    # ③b 0.5 位低于闸门等待价（两句话会打架）→ 不提
    it3b = row(price=9.00, ma5=10.20, ma10=10.60, ma20d=11.00, ma5_slope=-0.10,
               half_retrace=9.40,
               t_signals={"gate": {"blocked": True, "phase": "underwater",
                                   "wait_px": 9.60, "head": "⏳ 还在水下"}})
    p3b = plan_of(it3b)
    check("0.5 位" not in p3b["wait"]["text"],
          "0.5 位 < 闸门等待价 → 不许同时给两个打架的价", p3b["wait"]["text"])

    # ④ 没有 half_retrace 字段（旧数据/波段认不出）→ 不提、不炸
    p4 = plan_of(row(price=9.00, ma5=10.20, ma10=10.60, ma20d=11.00, ma5_slope=-0.10))
    check("0.5 位" not in p4["wait"]["text"], "没有字段 → 不凭空写 0.5 位")

    # ⑤ factguard：0.5 位数字写错 → 整句降级；写对 → 放行
    good = {"state": {"text": "下跌通道 · 现价 10.00"},
            "wait": {"text": "等反抽到本轮跌幅 0.5 位（12.00）附近滞涨再减。"}}
    q = factguard.guard_plan(copy.deepcopy(good), row(half_retrace=12.00))
    check(q["wait"]["text"] == good["wait"]["text"],
          "0.5 位写对 → 原句放行", q["wait"]["text"])
    bad = {"state": {"text": "下跌通道 · 现价 10.00"},
           "wait": {"text": "等反抽到本轮跌幅 0.5 位（99.99）附近滞涨再减。"}}
    q2 = factguard.guard_plan(bad, row(half_retrace=12.00))
    check("系统自检拦下" in q2["wait"]["text"],
          "0.5 位写错 → 整句降级（fail-closed）", q2["wait"]["text"])
    q3 = factguard.guard_plan(
        {"state": {"text": "x"}, "wait": {"text": "0.5 位（12.00）附近。"}},
        row())                      # 数据里没有 half_retrace
    check("系统自检拦下" in q3["wait"]["text"],
          "没数据却写 0.5 位 → 一样拦（不许凭空给数）", q3["wait"]["text"])
    factguard.reset()


# ---------------------------------------------------------------- 1d. 跌停日
def t_limit_down():
    """2026-11-16 兴森科技（002436）跌停暴露的三句错话，钉死不许再犯：

    ① 通用水下文案让跌停票写「等反抽到昨收 27.00 上方才减」＝等涨 11%；
    ② 「0.5 位 36.53 更稳的减仓区」离现价 50% 远，学员永远等不到；
    ③ 跌停封死时反T两步（先减→接回）根本无从谈起，卡片却照常说「等反抽」。

    正确口径：跌停价上不追卖（排队成交即地板），等开板后的反抽站上今日均价、
    涨不动了才减一档；明天继续跌停就等第一个放量反抽。
    有活卖出信号的跌停票仍在盯盘区（红线），但必须写「别追跌停价」。
    """
    print("\n1d. 跌停日专属话术（不追卖 · 等开板反抽 · 跌停价必须是真的）")
    factguard.reset()

    # ① 跌停 + 无活卖出（闸门在水下拦着）→ 观察区 limitdn，等开板反抽
    it = row(code="002436", price=24.31, prev_close=27.00, limit_dn_px=24.30,
             vwap=26.50, ma5=26.00, ma10=26.50, ma20d=27.00,
             hi20=30.00, lo20=24.00, ma5_slope=-0.50,
             t_signals={"gate": {"blocked": True, "wait_px": 27.00,
                                 "phase": "underwater",
                                 "head": "⏳ 现在不是减仓时点：还在水下"}})
    p = plan_of(it)
    check(p["zone"] == "observe" and p["key"] == "limitdn",
          "跌停 + 无活卖出 → 观察区 limitdn（不是通用 gated）",
          "%s/%s" % (p["zone"], p["key"]))
    check("今日跌停" in p["tag"], "tag 明确写「今日跌停」", p["tag"])
    check("24.30" in p["state"]["text"], "状态句写真实跌停价", p["state"]["text"])
    check("不追卖" in p["wait"]["text"] and "开板后的反抽" in p["wait"]["text"],
          "等待句写「不追卖 + 等开板反抽」", p["wait"]["text"])
    check("27.00" not in p["wait"]["text"],
          "等待句不再出现「等反抽到昨收 27.00」这种等涨 11% 的荒诞价",
          p["wait"]["text"])

    # ② 跌停 + 活卖出信号 → 仍在盯盘区（红线），但执行句写「别追跌停价」
    it2 = row(code="002436", price=24.31, prev_close=27.00, limit_dn_px=24.30,
              vwap=26.50, ma5=26.00, ma10=26.50, ma20d=27.00,
              hi20=30.00, lo20=24.00, ma5_slope=-0.50,
              t_signals={"stop_loss": {"active": True},
                         "gate": {"blocked": True, "wait_px": 27.00,
                                  "phase": "underwater", "head": "⏳ 还在水下"}})
    p2 = plan_of(it2)
    check(p2["zone"] == "watch" and p2["key"] == "sell",
          "跌停 + 活卖出 → 仍在盯盘区（卖出永远不藏）",
          "%s/%s" % (p2["zone"], p2["key"]))
    check("别追跌停价" in p2["tag"], "tag 写「别追跌停价」", p2["tag"])
    check("不追卖" in p2["wait"]["text"] and "开板后的反抽" in p2["wait"]["text"],
          "等待句同样是「不追卖、等开板反抽」", p2["wait"]["text"])

    # ③ 创业板 ±20% 跌停口径
    it3 = row(code="300903", price=56.28, prev_close=70.35, limit_dn_px=56.28,
              vwap=62.00, ma5=63.00, ma10=65.00, ma20d=66.00,
              ma5_slope=-0.50)
    p3 = plan_of(it3)
    check(p3["zone"] == "observe" and p3["key"] == "limitdn",
          "创业板贴着 20% 跌停价 → 同样进 limitdn", "%s/%s" % (p3["zone"], p3["key"]))
    check("56.28" in p3["state"]["text"], "跌停价 56.28 写进状态句", p3["state"]["text"])

    # ④ 非跌停（现价离跌停价远）→ 不触发 limitdn，走原有分支
    it4 = row(code="600000", price=10.00, prev_close=10.50, limit_dn_px=9.45,
              ma5=10.20, ma10=10.60, ma20d=11.00, ma5_slope=-0.10)
    p4 = plan_of(it4)
    check(p4["key"] != "limitdn",
          "现价 10.00 离跌停价 9.45 远 → 不误判跌停", p4["key"])

    # ⑤ factguard：跌停价写对放行、写错降级、没数不许写
    good = {"state": {"text": "今日跌停 · 现价 24.31 贴着跌停价（24.30）"},
            "wait": {"text": "等开板后的反抽再减一档。"}}
    q = factguard.guard_plan(copy.deepcopy(good), row(price=24.31, limit_dn_px=24.30))
    check(q["state"]["text"] == good["state"]["text"],
          "跌停价写对 → 原句放行", q["state"]["text"])
    bad = {"state": {"text": "今日跌停 · 现价 24.31 贴着跌停价（25.30）"},
           "wait": {"text": "等开板后的反抽再减一档。"}}
    q2 = factguard.guard_plan(bad, row(price=24.31, limit_dn_px=24.30))
    check("系统自检拦下" in q2["state"]["text"],
          "跌停价写错 → 整句降级（fail-closed）", q2["state"]["text"])
    q3 = factguard.guard_plan(
        {"state": {"text": "贴着跌停价（24.30）"}, "wait": {"text": "x"}},
        row(price=24.31))           # 数据里没有 limit_dn_px
    check("系统自检拦下" in q3["state"]["text"],
          "没数据却写跌停价 → 一样拦（不许凭空给数）", q3["state"]["text"])
    # ⑤b 旧 summary 没有 limit_dn_px 字段，但有 prev_close + code → 复核独立回算验真放行
    #    （2026-11-16 线上踩过：当天 16:14 的旧摘要没这个字段，跌停卡片被误降级）
    q4 = factguard.guard_plan(copy.deepcopy(good),
                              row(price=24.31, code="002436", prev_close=27.00))
    check(q4["state"]["text"] == good["state"]["text"],
          "旧数据没字段 → 按 prev_close 独立回算验真放行", q4["state"]["text"])

    # ⑥ 0.5 位距离上限：离现价 20%（>12%）的 0.5 位不许再写「更稳的减仓区」
    it6 = row(price=10.00, ma5=10.20, ma10=10.60, ma20d=11.00, ma5_slope=-0.10,
              half_retrace=12.00, wave_hi=15.0, wave_lo=9.0)
    p6 = plan_of(it6)
    check("0.5 位" not in p6["wait"]["text"],
          "0.5 位离现价 20% → 够不着，不写进等待句", p6["wait"]["text"])
    factguard.reset()


# ---------------------------------------------------------------- 1b. 话要跟着趋势/闸门原因变
def t_wording_follows_facts():
    """2026-11-11 真实池子验出来的两句错话，钉死不许再犯。

    ① 修复中的票（兴森科技/东方锆业）被写成「下跌通道可减一半以上」——它不是下跌通道；
    ② 恒润股份被闸门拦的原因是「反抽太浅」，却套了「水下减＝卖在地板上」。
       给的理由和真实原因对不上，学员就会按错的那条去理解。
    """
    print("\n1b. 措辞必须跟着真实趋势 / 闸门原因走")
    down = row(price=9.00, ma5=9.60, ma10=10.20, ma20d=10.80, ma5_slope=-0.20,
               t_signals={"fan_sell": {"active": True}})
    p = plan_of(down)
    check("一半以下" in p["wait"]["text"], "下跌通道 → 才说可以减到一半以下", p["wait"]["text"])

    up = row(price=11.00, ma5=10.20, ma10=10.60, ma20d=11.00, ma5_slope=0.20,
             t_signals={"fan_sell": {"active": True}})
    p = plan_of(up)
    check("下跌通道" not in p["wait"]["text"] and "一半以上" not in p["wait"]["text"],
          "修复中 → 不许说「下跌通道可减一半以上」", p["wait"]["text"])

    for phase, must, mustnot in (
            ("underwater", "水下", "反抽太浅"),
            ("weak_rebound", "反抽太浅", "水下"),
            ("below_vwap", "均价", "水下")):
        it = row(price=9.28, ma5=9.33, ma10=9.80, ma20d=10.20,
                 t_signals={"gate": {"blocked": True, "phase": phase,
                                     "head": "⏳ 现在不是减仓时点：%s" % phase,
                                     "wait_px": 9.34}})
        p = plan_of(it)
        check(must in p["wait"]["text"] and mustnot not in p["wait"]["text"],
              "闸门原因=%s → 用对应那句话" % phase, p["wait"]["text"])


# ---------------------------------------------------------------- 2. 观察区该收的票
def t_observe_rules():
    print("\n2. 不适合做T的票必须进观察区（用户点名的三类）")
    # (1) 下跌通道、反抽没走出来
    p = plan_of(row(price=9.20, ma5=9.60, ma10=10.20, ma20d=10.80, ma5_slope=-0.20))
    check(p["zone"] == "observe" and p["key"] == "down",
          "下跌通道 → 观察区", "%s/%s" % (p["zone"], p["key"]))
    check("等反抽" in p["tag"], "标签写明等反抽", p["tag"])

    # (2) 波动太小 —— 做了也吃不到 3% 价差（做T很难解套）
    p = plan_of(row(price=6.20, ma5=6.19, ma10=6.18, ma20d=6.17,
                    hi20=6.28, lo20=6.05, ma5_slope=0.01))
    check(p["zone"] == "observe" and p["key"] == "flat",
          "20日振幅 <8% → 观察区（空间不足）", "%s/%s" % (p["zone"], p["key"]))
    check("振幅" in p["state"]["text"], "状态句说明振幅太小", p["state"]["text"])

    # (3) 横盘中间位：不猜方向，等走到边沿
    p = plan_of(row(price=10.00, ma5=10.02, ma10=10.00, ma20d=10.01,
                    hi20=11.00, lo20=9.00, ma5_slope=0.0))
    check(p["zone"] == "observe" and p["key"] == "mid",
          "横盘中间位 → 观察区", "%s/%s" % (p["zone"], p["key"]))

    # (4) 数据没取到：不猜、不给点
    p = plan_of(row(error="取数失败", price=None))
    check(p["zone"] == "observe" and p["key"] == "data",
          "没有行情 → 观察区（数据待更新）", "%s/%s" % (p["zone"], p["key"]))


# ---------------------------------------------------------------- 3. 盯盘区该收的票
def t_watch_rules():
    print("\n3. 今天真有 T 点的票必须进盯盘区")
    # (1) 下跌通道但反抽已经走出来（兴森科技式：高出 MA5 3% 以上）→ 就地减
    p = plan_of(row(price=10.60, ma5=10.20, ma10=10.60, ma20d=11.00, ma5_slope=-0.02))
    check(p["zone"] == "watch" and p["key"] == "rebound",
          "下跌通道+反抽已到 → 盯盘区（就地减）", "%s/%s" % (p["zone"], p["key"]))

    # (2) 已减仓、价差够、三关全过 → 可以接回
    it = row(price=9.60, ma5=9.50, ma10=9.80, ma20d=10.00,
             hit=True, gates={"g1": True, "g2": True, "g3": True, "passed": 3},
             tlog=[{"t": "10:35", "kind": "zheng_sell", "action": "SELL", "price": 10.00}])
    p = plan_of(it, {"trend": trend_of_row(it), "act": {"tone": "ok"}})
    check(p["zone"] == "watch" and p["key"] == "buy",
          "已减+价差够 → 盯盘区（可以接回）", "%s/%s" % (p["zone"], p["key"]))
    check("10.00" in p["state"]["text"], "状态句带上减仓价", p["state"]["text"])

    # (3) 已减仓、价差不够 → 仍盯盘，但明说「先不接」
    it2 = row(price=9.95, ma5=9.50, ma10=9.80, ma20d=10.00,
              tlog=[{"t": "10:35", "kind": "zheng_sell", "action": "SELL", "price": 10.00}])
    p = plan_of(it2)
    check(p["zone"] == "watch" and p["key"] == "hold",
          "已减+没价差 → 盯盘区（等接回）", "%s/%s" % (p["zone"], p["key"]))
    check("先不接" in p["wait"]["text"], "明说先不接", p["wait"]["text"])

    # (4) 三关全过但今天没减 → 盯盘，等上方减仓位（不是加仓）
    it3 = row(price=9.60, ma5=9.50, ma10=9.80, ma20d=10.00, hit=True,
              gates={"g1": True, "g2": True, "g3": True, "passed": 3})
    p = plan_of(it3, {"trend": trend_of_row(it3), "act": {"tone": "ok"}})
    check(p["zone"] == "watch" and p["key"] == "trim",
          "三关全过未减 → 盯盘区（等减仓位）", "%s/%s" % (p["zone"], p["key"]))
    check("加仓" in p["state"]["text"] + p["wait"]["text"],
          "把「这一笔是加仓不是接回」说清楚",
          p["state"]["text"] + " / " + p["wait"]["text"])


# ---------------------------------------------------------------- 4. 出口数字
def t_numbers():
    print("\n4. 分区卡片上的数字必须过事实闸门")
    it = row(price=9.28, ma5=9.33, ma10=9.80, ma20d=10.20, ma5_slope=-0.05)
    p = plan_of(it)
    check(not factguard.check_text(p["state"]["text"], it), "状态句数字对得上",
          str(factguard.check_text(p["state"]["text"], it)))
    check(not factguard.check_text(p["wait"]["text"], it), "等待句数字对得上",
          str(factguard.check_text(p["wait"]["text"], it)))

    bad = copy.deepcopy(p)
    bad["state"]["text"] = "下跌通道 · 现价 99.99 在 MA5（8.88）下方 5.0%"
    fixed = factguard.guard_plan(bad, it)
    check("99.99" not in fixed["state"]["text"] and "8.88" not in fixed["state"]["text"],
          "写错价 → 整句降级、不把错数发出去", fixed["state"]["text"])


# ---------------------------------------------------------------- 5. 随机遍历
def t_random(n=1500):
    print("\n5. 随机 %d 组行情：分区不崩、红线不破、编号连续" % n)
    rnd = random.Random(20261111)
    bad_red = bad_field = 0
    zones = {"watch": 0, "observe": 0}
    for _ in range(n):
        price = round(rnd.uniform(2, 60), 2)
        ma5 = round(price * rnd.uniform(0.9, 1.1), 2)
        ma10 = round(ma5 * rnd.uniform(0.93, 1.07), 2)
        ma20 = round(ma10 * rnd.uniform(0.93, 1.07), 2)
        lo20 = round(min(price, ma20) * rnd.uniform(0.85, 1.0), 2)
        hi20 = round(max(price, ma20) * rnd.uniform(1.0, 1.15), 2)
        ts = {}
        if rnd.random() < 0.25:
            ts[rnd.choice(("stop_loss", "fan_sell", "zheng_sell"))] = {"active": True}
        if rnd.random() < 0.3:
            ts["gate"] = {"blocked": True, "wait_px": round(price * 1.02, 2),
                          "head": "⏳ 现在不是减仓时点：还在水下"}
        it = row(price=price, ma5=ma5, ma10=ma10, ma20d=ma20, hi20=hi20, lo20=lo20,
                 ma5_slope=round(rnd.uniform(-0.4, 0.4), 3),
                 hit=rnd.random() < 0.2, t_signals=ts,
                 gates={"g1": rnd.random() < 0.5, "g2": rnd.random() < 0.5,
                        "g3": rnd.random() < 0.5, "passed": 0},
                 tlog=([{"t": "10:35", "kind": "zheng_sell", "action": "SELL",
                         "price": round(price * 1.05, 2)}] if rnd.random() < 0.25 else []))
        if rnd.random() < 0.05:
            it["price"] = None
        g = {"trend": trend_of_row(it),
             "act": {"tone": rnd.choice(("ok", "warn", "danger"))}}
        p = watch.t_plan(it, g)
        zones[p["zone"]] = zones.get(p["zone"], 0) + 1
        if p["zone"] not in ("watch", "observe"):
            bad_field += 1
        if not p["tag"] or not p["state"]["text"] or not p["wait"]["text"]:
            bad_field += 1
        live = any((ts.get(k) or {}).get("active")
                   for k in ("stop_loss", "fan_sell", "zheng_sell"))
        gated = bool((ts.get("gate") or {}).get("blocked"))
        # 红线：有活卖出信号、且闸门没拦 → 必须在盯盘区
        # 没有行情（price=None）时本来就不该给点，走「数据待更新」不算藏卖出
        if live and not gated and it["price"] is not None and p["zone"] != "watch":
            bad_red += 1
    check(bad_red == 0, "无一只「有卖出信号却进观察区」", "bad=%d" % bad_red)
    check(bad_field == 0, "每只票都有 zone/tag/状态/等待句", "bad=%d" % bad_field)
    print("     两区分布：盯盘 %d / 观察 %d" % (zones.get("watch", 0), zones.get("observe", 0)))


# ---------------------------------------------------------------- 6. 编号
def t_numbering():
    print("\n6. 两区各自从 1 开始连续编号（真实池子）")
    st = watch.state("legacy", "jietuo")
    for zone, key in (("watch", "zone_watch"), ("observe", "zone_observe")):
        nos = [(x.get("plan") or {}).get("no") for x in st["items"]
               if (x.get("plan") or {}).get("zone") == zone]
        check(nos == list(range(1, len(nos) + 1)),
              "%s 区编号连续：%s" % (zone, nos), str(nos))
        check(st.get(key) == len(nos), "state() 的 %s 计数一致" % key,
              "%s vs %s" % (st.get(key), len(nos)))
    check(all(x.get("plan") for x in st["items"]), "每只票都带 plan")


def main():
    t_red_line()
    t_wording_follows_facts()
    t_half_retrace()
    t_limit_down()
    t_observe_rules()
    t_watch_rules()
    t_numbers()
    t_random()
    t_numbering()
    print("\n%s  共 %d 项，失败 %d 项" % ("❌ FAIL" if FAILS else "✅ PASS", CASES[0], len(FAILS)))
    if FAILS:
        for f in FAILS:
            print("   -", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
