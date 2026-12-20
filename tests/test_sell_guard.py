# -*- coding: utf-8 -*-
"""反T卖出守卫 · 回归测试（零网络依赖，可直接当部署闸门跑）

背景（2026-11-09 兴森科技 002436 事故）：
    09:35 现价 25.58、昨收 25.65（水下），系统却记了一条「先减一档、减仓位 25.90」，
    当天最高 27.72 出现在 10:30 之后 —— 学员照着做就是卖在起涨点前面。

    根因不是判据不够严，是方向反了：取不到数据时闸门返回「没触发 → 放行」。
    所以本测试的重点不是「文案对不对」，而是**证明没有任何一条路径能放出非法卖点**。

跑法：
    /usr/bin/python3 tests/test_sell_guard.py          # 离线全量（部署前必跑）
    /usr/bin/python3 tests/test_sell_guard.py --live   # 额外用真实行情复现 002436 事故现场

任何一条 FAIL → 退出码 1 → 部署脚本必须中止。
"""
import os
import random
import sys
import time
import traceback

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import pandas as pd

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


# ---------------------------------------------------------------- 构造假行情
def mk_res(price=27.00, pre=25.65, vwap=26.50, low=25.07,
           bars=13, hm="10:30", bar_date=None, skew=0.0, zero_vol=False):
    """按指定实况造一份最小 res（只含闸门会读的字段）。"""
    today = time.strftime("%Y-%m-%d")
    bar_date = bar_date or today
    end = pd.Timestamp("%s %s:00" % (bar_date, hm))
    times = [end - pd.Timedelta(minutes=5 * (bars - 1 - i)) for i in range(bars)]
    bar_close = price * (1 + skew)
    closes = [vwap] * (bars - 1) + [bar_close]
    vols = [0] * bars if zero_vol else [10000] * (bars - 1) + [1]
    lows = [low] * bars
    df = pd.DataFrame({"time": times, "close": closes, "low": lows, "volume": vols})
    daily_close = pre if bar_date != today else price
    return {
        "code": "TEST", "name": "测试",
        "m5": {"df": df},
        "daily": {"close": price,
                  "daily_tail": pd.DataFrame({"close": [pre * 0.98, pre, daily_close]})},
    }


def all_sell_active():
    return {k: {"active": True, "rule": "x", "triggers": []} for k in watch.SELL_KEYS}


def oracle(price, pre, vwap, low, bars, hm):
    """独立实现一遍规则（不复用被测代码），作为对照答案。"""
    if bars < 6:
        return False
    if "09:30" <= hm < "10:00":
        return False
    if not pre or price < pre - 1e-6:
        return False
    if vwap and price < vwap - 1e-6:
        return False
    if low and (price / low - 1) * 100 < 2.0 - 1e-6:
        return False
    return True


# ---------------------------------------------------------------- 1. 事故现场
def t_incident():
    print("\n[1] 兴森科技 002436 · 09:35 事故现场必须判「不许减」")
    res = mk_res(price=25.58, pre=25.65, vwap=25.58, low=25.07, bars=1, hm="09:35")
    g = watch.revert_gate(res)
    check(g["blocked"] and not g["allowed"], "09:35 一根5分钟 → 拦下", g.get("phase"))
    ts = all_sell_active()
    watch.apply_revert_gate(ts, res)
    left = [k for k in watch.SELL_KEYS if ts[k]["active"]]
    check(left == [], "三个卖出信号全被剥掉", str(left))
    check(bool(ts.get("gate", {}).get("wait_px")), "给出「等到哪个价再减」",
          str(ts.get("gate", {}).get("wait_px")))

    # 同一天 10:30：真的站上均价、真反弹 7.7% → 必须允许（防止闸门变成"永远不卖"）
    res2 = mk_res(price=27.00, pre=25.65, vwap=26.50, low=25.07, bars=13, hm="10:30")
    g2 = watch.revert_gate(res2)
    check(g2["allowed"] and not g2["blocked"], "10:30 真反弹 → 放行（反向对照）", g2.get("phase"))


# ---------------------------------------------------------------- 2. 五道锁
def t_locks():
    print("\n[2] 五道锁逐条验证")
    cases = [
        ("数据不是今天（行情没更新）", dict(bar_date="2026-11-06"), "data_unreliable"),
        ("昨收对不上/现价与K线不一致", dict(skew=0.05), "data_unreliable"),
        ("当日成交量为0算不出均价", dict(zero_vol=True), "data_unreliable"),
        ("开盘不足40分钟", dict(bars=3, hm="09:50"), "open"),
        ("还在水下", dict(price=25.00, vwap=24.9, low=24.5), "underwater"),
        ("翻红但在均价下方", dict(price=26.20, vwap=26.50), "below_vwap"),
        ("反抽太浅（距最低<2%）", dict(price=25.40, pre=25.30, vwap=25.35, low=25.20),
         "weak_rebound"),
    ]
    for name, kw, phase in cases:
        res = mk_res(**kw)
        g = watch.revert_gate(res)
        check(g["blocked"] and g["phase"] == phase, name, "得到 %s" % g.get("phase"))
        ts = all_sell_active()
        watch.apply_revert_gate(ts, res)
        left = [k for k in watch.SELL_KEYS if ts[k]["active"]]
        check(left == [], name + " → 卖出信号已剥离", str(left))

    # 数据全无：最容易 fail-open 的情况
    print("\n[2b] 行情拿不到时（最危险的 fail-open 场景）")
    for name, bad in [("m5 为空", {"code": "T", "m5": {"df": pd.DataFrame()},
                                   "daily": {"close": 1, "daily_tail": pd.DataFrame({"close": [1]})}}),
                      ("整个 res 是空 dict", {}),
                      ("daily 字段缺失", {"code": "T", "m5": {"df": pd.DataFrame(
                          {"time": [pd.Timestamp("2026-11-09 10:30")], "close": [10.0],
                           "low": [9.9], "volume": [100]})}})]:
        g = watch.revert_gate(bad)
        check(g["blocked"] and not g["allowed"], name + " → 拦下", str(g.get("phase")))
        ts = all_sell_active()
        watch.apply_revert_gate(ts, bad)
        left = [k for k in watch.SELL_KEYS if ts[k]["active"]]
        check(left == [], name + " → 卖出信号已剥离", str(left))


# ---------------------------------------------------------------- 3. 不变量
def t_invariant():
    print("\n[3] 硬不变量：闸门没过，active 的卖出信号必须为 0")
    ts = all_sell_active()
    bad = watch._assert_no_sell(ts, ctx="test")
    check(sorted(bad) == sorted(watch.SELL_KEYS), "兜底剥离生效", str(bad))
    check(not any(ts[k]["active"] for k in watch.SELL_KEYS), "剥离后无残留")
    check(all(ts[k]["gated"] for k in watch.SELL_KEYS), "被剥离的打上 gated 标记")


# ---------------------------------------------------------------- 4. 读库复核
def t_sell_block_reason():
    print("\n[4] 推送/读库复核 sell_block_reason：字段缺失一律拦（fail-closed）")
    today = time.strftime("%Y-%m-%d")
    ok = {"price": 27.0, "prev_close": 25.65, "vwap": 26.5, "day_low": 25.07,
          "day_bars": 13, "bar_date": today}
    check(watch.sell_block_reason(ok) == "", "完整且合规 → 放行")
    for name, patch in [
        ("没有 prev_close", {"prev_close": None}),
        ("没有 bar_date", {"bar_date": None}),
        ("bar_date 是昨天", {"bar_date": "2026-11-06"}),
        ("没有 day_bars", {"day_bars": 0}),
        ("还在水下", {"price": 25.0}),
        ("均价下方", {"price": 26.2}),
        ("反抽太浅", {"price": 25.4, "day_low": 25.0, "vwap": 25.2}),
        ("摘要根本不是 dict", None),
    ]:
        s = None if patch is None else {**ok, **patch}
        r = watch.sell_block_reason(s)
        check(bool(r), name + " → 拦下", repr(r))


# ---------------------------------------------------------------- 5. 随机全遍历
def t_property(n=4000):
    print("\n[5] 随机全遍历 %d 组：闸门放行结果必须与独立规则完全一致" % n)
    random.seed(20261109)
    bad = []
    for _ in range(n):
        pre = round(random.uniform(5, 60), 2)
        price = round(pre * random.uniform(0.90, 1.10), 2)
        vwap = round(random.uniform(min(pre, price) * 0.98, max(pre, price) * 1.02), 2)
        low = round(min(pre, price, vwap) * random.uniform(0.90, 1.0), 2)
        bars = random.choice([1, 2, 5, 6, 7, 13, 24, 48])
        hm = random.choice(["09:35", "09:50", "10:00", "10:30", "11:15", "13:30", "14:55"])
        price = max(price, low)          # 现价不可能低于当日最低
        g = watch.revert_gate(mk_res(price=price, pre=pre, vwap=vwap, low=low,
                                     bars=bars, hm=hm))
        want = oracle(price, pre, vwap, low, bars, hm)
        if bool(g["allowed"]) != want:
            bad.append((price, pre, vwap, low, bars, hm, g["allowed"], g["phase"], want))
    check(not bad, "全部一致", "%d 组不一致，前 3 组：%s" % (len(bad), bad[:3]))

    # 反向再验一次最关键的一条：任何 allowed=True 的组合，都不可能 price<pre
    illegal = []
    for _ in range(2000):
        pre = round(random.uniform(5, 60), 2)
        price = round(pre * random.uniform(0.85, 0.999), 2)
        low = round(price * 0.95, 2)
        g = watch.revert_gate(mk_res(price=price, pre=pre, vwap=price * 0.98,
                                     low=low, bars=24, hm="11:00"))
        if g["allowed"]:
            illegal.append((price, pre, g["phase"]))
    check(not illegal, "水下（price<昨收）绝无放行", str(illegal[:3]))


# ---------------------------------------------------------------- 6. 读库自愈
def t_state_heal():
    print("\n[6] state() 读库自愈：旧摘要（缺实况字段）里的卖点必须被剥掉")
    real_load, real_tlog = watch.load, watch.tlog_today
    try:
        watch.load = lambda uid: {"items": [{
            "code": "002436", "name": "兴森科技", "mode": "jietuo", "cost": 33.01,
            "summary": {"code": "002436", "name": "兴森科技", "price": 25.58,
                        "t_signals": all_sell_active(),
                        "hit": False, "near": False, "score": 0, "level": "D"}}],
            "last_scan_date": time.strftime("%Y-%m-%d")}
        watch.tlog_today = lambda uid: {}
        st = watch.state(watch.LEGACY_UID)
        it = st["items"][0]
        left = [k for k in watch.SELL_KEYS
                if (it["t_signals"].get(k) or {}).get("active")]
        check(left == [], "旧摘要里的卖点被剥掉", str(left))
        check(it["t_signals"].get("gate", {}).get("blocked") is True,
              "并挂上「现在不卖」的闸门说明")
        check((it.get("guide") or {}).get("act", {}).get("tone") != "danger",
              "详情动作不是「先减」")
    finally:
        watch.load, watch.tlog_today = real_load, real_tlog


# ---------------------------------------------------------------- 7. 推送端
def t_monitor():
    print("\n[7] 推送端最后一道锁：水下卖点一条都不推")
    import watch_monitor as wm
    real = (wm.watch.load, wm.watch.tlog_today, wm.already_pushed)
    try:
        today = time.strftime("%Y-%m-%d")
        def mk_summary(price, pre):
            # 真实情形：一只票同一时刻只有一个卖出信号 active。
            # 三个都点亮会触发「让路压制」，测的就不是复核这道锁了。
            return {"code": "002436", "name": "兴森科技", "price": price,
                    "prev_close": pre, "vwap": price, "day_low": price,
                    "day_bars": 13, "bar_date": today,
                    "t_signals": {"fan_sell": {"active": True, "triggers": []}}}
        for name, s, want in [
            ("水下", mk_summary(25.58, 25.65), []),
            ("安全（水上均价上）", {**mk_summary(27.0, 25.65), "vwap": 26.5,
                                    "day_low": 25.07}, ["fansell"]),
        ]:
            wm.watch.load = lambda uid, s=s: {"items": [
                {"code": "002436", "name": "兴森科技", "cost": 33.01,
                 "mode": "jietuo", "summary": s}]}
            wm.watch.tlog_today = lambda uid: {}
            wm.already_pushed = lambda *a, **k: False
            ev = wm.pick_events({}, {"per_user": {"legacy": {"fansells": ["002436"]}}},
                                "legacy")
            got = [e["kind"] for e in ev]
            check(got == want, "%s → 推送事件 %s" % (name, got or "无"), str(got))
    finally:
        wm.watch.load, wm.watch.tlog_today, wm.already_pushed = real


# ---------------------------------------------------------------- 8. 真行情
def t_live():
    print("\n[8] 真实行情复现（--live）：002436 今日实况")
    from engine.signal_engine import analyze
    watch.SELL_KEYS  # noqa
    res = analyze("002436", "兴森科技", "standard", 33.01)
    st = watch._session_stats(res)
    g = watch.revert_gate(res, st)
    print("    今日：现价 %s / 昨收 %s / 均价 %s / 最低 %s / %s 根 · 数据可信=%s"
          % (watch._px(st.get("price")), watch._px(st.get("pre_close")),
             watch._px(st.get("vwap")), watch._px(st.get("low")),
             st.get("bars"), st.get("ok")))
    print("    闸门：allowed=%s phase=%s" % (g["allowed"], g.get("phase") or "-"))
    if g["allowed"]:
        check(st["price"] >= st["pre_close"], "放行时必然不在水下")
        check(not st.get("vwap") or st["price"] >= st["vwap"], "放行时必然站上均价")
    check(True, "真实数据未触发异常")


def main():
    t0 = time.time()
    print("=" * 68)
    print("反T卖出守卫 · 回归测试")
    print("=" * 68)
    for fn in (t_incident, t_locks, t_invariant, t_sell_block_reason,
               t_property, t_state_heal, t_monitor):
        try:
            fn()
        except Exception:
            FAILS.append("%s 抛异常\n%s" % (fn.__name__, traceback.format_exc()))
            print("  ✗ %s 抛异常" % fn.__name__)
    if "--live" in sys.argv:
        try:
            t_live()
        except Exception as e:
            print("  ! 真实行情不可用（不计入失败）：%s" % e)
    print("\n" + "=" * 68)
    if FAILS:
        print("❌ 失败 %d / %d 项：\n" % (len(FAILS), CASES[0]))
        for f in FAILS:
            print("   - " + f)
        print("\n🚫 这套守卫没通过，不允许部署。")
        return 1
    print("✅ 全部 %d 项通过（%.1fs）· 卖出守卫有效" % (CASES[0], time.time() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
