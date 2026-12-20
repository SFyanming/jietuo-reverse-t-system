# -*- coding: utf-8 -*-
"""两级漏斗 / 出口护栏 测试（零网络，全部用合成数据与桩）

覆盖五块：
  1. netguard  令牌桶、按域名熔断、半开、网络错误判定
  2. quote_batch  解析、无效/停牌丢弃、代码→符号、分块、TTL 缓存、异常不抛
  3. pool_gate  build_daily 三种分支、_pick 与 module0 口径一致、滞回判定
  4. tier_pick  未平减仓强制留池、新入池限流、失败率高退回全量、出池不丢票
  5. wiring     scan_tiered 走 tier_pick；scan(jobs_filter=None) 行为不变

跑法：/usr/bin/python3 tests/test_tiered_scan.py
"""
import os
import sys
import datetime as dtmod

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import pandas as pd
import numpy as np

import watch
from engine import netguard, quote_batch, pool_gate, module0

PASS = 0
FAIL = 0


def ok(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✓ %s" % name)
    else:
        FAIL += 1
        print("  ✗ %s %s" % (name, extra))


def section(t):
    print("\n== %s ==" % t)


# ============================================================
# 1. netguard
# ============================================================
def test_netguard():
    section("1. 出口护栏：令牌桶 + 按域名熔断")

    class FakeClock:
        def __init__(self):
            self.t = 1000.0

        def __call__(self):
            return self.t

        def advance(self, s):
            self.t += s

    clk = FakeClock()
    saved = (netguard.RATE, netguard.BURST, netguard.FAIL_THRESHOLD, netguard.COOLDOWN,
             netguard.ENABLED)
    netguard.RATE, netguard.BURST = 5.0, 5.0
    netguard.FAIL_THRESHOLD, netguard.COOLDOWN = 3, 10.0
    netguard.ENABLED = True
    netguard._set_clock(clk, sleep_fn=lambda s: clk.advance(s))
    netguard.reset()

    # 桶是 5 个令牌：前 5 次立即通过，第 6 次要等
    for i in range(5):
        netguard.acquire(host="a.com")
    ok("桶满时 5 次请求不排队", netguard.state()["waited"] == 0)

    netguard.acquire(host="a.com")
    ok("第 6 次请求排队等待", netguard.state()["waited"] >= 1)

    clk.advance(10)                     # 补 50 个令牌
    netguard.acquire(host="a.com")
    ok("时间推进后令牌补充", netguard.state()["tokens"] > 0)

    # 熔断：a.com 连失 3 次 → 只有 a.com 被熔断
    netguard.reset()
    for _ in range(3):
        netguard.report_fail("a.com")
    ok("a.com 达到阈值后熔断", netguard.is_open("a.com"))
    ok("b.com 不受影响（关键：按域名隔离）", not netguard.is_open("b.com"))
    try:
        netguard.acquire(host="a.com")
        ok("熔断域名请求被拒绝", False)
    except netguard.CircuitOpen:
        ok("熔断域名请求被拒绝", True)
    netguard.acquire(host="b.com")      # 不应抛
    ok("健康域名照常放行", True)

    # 冷却 → 半开 → 成功闭合
    clk.advance(11)
    netguard.acquire(host="a.com")
    ok("冷却结束进入半开并放行试探", netguard.state()["hosts"]["a.com"]["half_open"])
    netguard.report_ok("a.com")
    ok("试探成功后熔断闭合", not netguard.is_open("a.com"))

    # 半开失败 → 立刻再熔断
    clk.advance(11)
    for _ in range(3):
        netguard.report_fail("a.com")
    clk.advance(11)
    netguard.acquire(host="a.com")
    netguard.report_fail("a.com")
    ok("半开再次失败立刻重新熔断", netguard.is_open("a.com"))

    # 网络错误判定
    class E404(Exception):
        code = 404

    class E501(Exception):
        code = 501

    ok("HTTP 501 算网络级失败", netguard.is_network_error(E501()))
    ok("HTTP 404 不算（数据问题不是风控）", not netguard.is_network_error(E404()))
    ok("超时算网络级失败", netguard.is_network_error(TimeoutError("timed out")))
    ok("空数据 RuntimeError 不算", not netguard.is_network_error(
        RuntimeError("未返回 sh600519 的 day 数据")))

    ok("host_of 从 URL 取域名",
       netguard.host_of("https://ifzq.gtimg.cn/appstock/app/x") == "ifzq.gtimg.cn")
    ok("host_of 传域名原样返回", netguard.host_of("qt.gtimg.cn") == "qt.gtimg.cn")

    netguard._set_clock(__import__("time").monotonic, __import__("time").sleep)
    (netguard.RATE, netguard.BURST, netguard.FAIL_THRESHOLD, netguard.COOLDOWN,
     netguard.ENABLED) = saved
    netguard.reset()


# ============================================================
# 2. quote_batch
# ============================================================
def _fake_quote_line(code, price, prev, high=None, low=None, vol=100000, amt=100000,
                     name="测试股", days="20261109", t="150000"):
    f = ["0"] * 88
    f[0], f[1], f[2] = "1", name, code
    f[3], f[4], f[5] = "%.2f" % price, "%.2f" % prev, "%.2f" % prev
    f[30] = days + t
    f[33] = "%.2f" % (high if high is not None else price)
    f[34] = "%.2f" % (low if low is not None else price)
    f[36] = str(vol)
    f[37] = str(amt)
    f[47], f[48] = "%.2f" % (prev * 1.1), "%.2f" % (prev * 0.9)
    sym = quote_batch.symbol(code)
    return 'v_%s="%s";' % (sym, "~".join(f))


def test_quote_batch():
    section("2. 批量报价")

    d = quote_batch.parse_text(_fake_quote_line("600519", 1444.99, 1453.0, 1449.99, 1435.08,
                                                24801, 357841))
    s = d.get("600519")
    ok("解析出代码", s is not None)
    ok("现价/昨收/开", s and s["price"] == 1444.99 and s["prev_close"] == 1453.0)
    ok("最高/最低", s and s["high"] == 1449.99 and s["low"] == 1435.08)
    ok("成交量/成交额", s and s["volume"] == 24801 and s["amount"] == 357841)
    ok("VWAP = 额×100/量", s and abs(s["vwap"] - 1442.849) < 0.01)
    ok("涨跌停", s and s["limit_up"] == 1598.30)

    # 停牌（价 0）必须丢弃，且不能变成「价格 0」
    d2 = quote_batch.parse_text(_fake_quote_line("000001", 0.0, 10.0))
    ok("停牌价 0 直接丢弃", "000001" not in d2)

    # 字段不足
    short = 'v_sh600000="1~X~600000~10.0~9.9";'
    ok("字段不足 40 丢弃", quote_batch.parse_text(short) == {})

    # 错误页 / 空
    ok("错误页不抛且返回空", quote_batch.parse_text("<html>error</html>") == {})
    ok("空串返回空", quote_batch.parse_text("") == {})

    # 多条混排，坏的一条不影响好的
    mixed = _fake_quote_line("600519", 10, 9.9) + _fake_quote_line("000001", 0, 9.9) \
        + _fake_quote_line("300383", 5.5, 5.4)
    ok("多条混排只保留有效", set(quote_batch.parse_text(mixed)) == {"600519", "300383"})

    # 代码 → 符号
    ok("沪市 6 开头", quote_batch.symbol("600519") == "sh600519")
    ok("深市 0 开头", quote_batch.symbol("000001") == "sz000001")
    ok("创业板 3 开头", quote_batch.symbol("300383") == "sz300383")
    ok("北交所 92 开头走 bj（data_fetch 里会错归 sh）",
       quote_batch.symbol("920000") == "bj920000")
    ok("指数", quote_batch.symbol("999999") == "sh000001")

    # 分块：1000 只 → 3 块（400/400/200）
    calls = []
    saved_req = quote_batch._request
    quote_batch._request = lambda chunk: (calls.append(len(chunk)), {})[1]
    quote_batch.clear()
    quote_batch.fetch(["%06d" % i for i in range(1000)], ttl=0)
    ok("1000 只切成 3 块", calls == [400, 400, 200], extra=str(calls))

    # TTL 命中不再发请求
    calls.clear()
    quote_batch.clear()
    quote_batch._request = lambda chunk: {"%s" % chunk[0].zfill(6): {"price": 1.0}}
    quote_batch.fetch(["600519", "000001"], ttl=60)
    n1 = len(calls)
    quote_batch.fetch(["600519", "000001"], ttl=60)
    ok("TTL 内第二次请求不再出网", len(calls) == n1)

    # 请求异常不抛
    def boom(chunk):
        raise RuntimeError("网络炸了")

    quote_batch._request = boom
    quote_batch.clear()
    got = quote_batch.fetch(["600519"], ttl=0)
    ok("底层异常时 fetch 不抛、返回空", got == {})

    quote_batch._request = saved_req
    quote_batch.clear()


# ============================================================
# 3. pool_gate
# ============================================================
def _daily(closes, start="2026-05-01"):
    n = len(closes)
    t = pd.date_range(start, periods=n, freq="D")
    return pd.DataFrame({"time": t,
                         "open": closes, "high": [c * 1.01 for c in closes],
                         "low": [c * 0.99 for c in closes],
                         "close": closes, "volume": [100000] * n})


def _quote(price, day="2026-11-09", vol=100000):
    return {"code": "600000", "name": "测试", "price": price, "prev_close": price,
            "open": price, "high": price * 1.01, "low": price * 0.99,
            "volume": vol, "amount": vol * price / 100.0, "vwap": price,
            "limit_up": price * 1.1, "limit_down": price * 0.9,
            "quote_time": day.replace("-", "") + "150000"}


def test_pool_gate():
    section("3. 入口筛查与滞回")

    hist = _daily([10.0] * 119 + [10.0])

    # build_daily：历史最后一根 = 今天 → 覆盖
    q = _quote(10.5, day="2026-11-09")
    hist_today = _daily([10.0] * 119 + [10.0])
    hist_today["time"] = pd.date_range("2026-07-13", periods=120, freq="D")
    # 保证最后一根是 2026-11-09
    hist_today["time"] = pd.date_range(end="2026-11-09", periods=120, freq="D")
    d1 = pool_gate.build_daily(hist_today, q)
    ok("今天是最后一根 → 就地覆盖", len(d1) == 120 and float(d1["close"].iloc[-1]) == 10.5)
    ok("覆盖后 high 用报价", float(d1["high"].iloc[-1]) == q["high"])

    # 历史到昨天 → 追加今日
    hist_y = _daily([10.0] * 120)
    hist_y["time"] = pd.date_range(end="2026-11-08", periods=120, freq="D")
    d2 = pool_gate.build_daily(hist_y, q)
    ok("历史到昨天 → 追加今日一根", len(d2) == 121)
    ok("追加的收盘价来自报价", float(d2["close"].iloc[-1]) == 10.5)

    # 历史比报价新 → 不动
    hist_f = _daily([10.0] * 120)
    hist_f["time"] = pd.date_range(end="2026-11-10", periods=120, freq="D")
    d3 = pool_gate.build_daily(hist_f, q)
    ok("历史比报价新 → 原样返回", len(d3) == 120 and float(d3["close"].iloc[-1]) == 10.0)

    # 报价异常（high=0）→ 不拼
    bad_q = dict(q, high=0.0)
    d4 = pool_gate.build_daily(hist_y, bad_q)
    ok("报价字段异常时不拼今日", len(d4) == 120)

    # _pick 与 module0 的 sup_near 同口径
    sup = [{"名": "MA20", "价": 10.0, "距现价%": 0.0},
           {"名": "MA60", "价": 11.0, "距现价%": -9.0}]
    d, s = pool_gate._pick(sup, 10.2, module0.SUP_NEAR_DOWN, module0.SUP_NEAR_UP)
    ok("_pick 命中 2% 距离", d is not None and abs(d - 0.02) < 1e-9)
    d, _ = pool_gate._pick(sup, 10.31, module0.SUP_NEAR_DOWN, module0.SUP_NEAR_UP)
    ok("_pick 3.1% 超出 3% 口径 → 不命中", d is None)
    d, _ = pool_gate._pick(sup, 10.39, module0.SUP_NEAR_DOWN, pool_gate.POOL_OUT_UP)
    ok("_pick 3.9% 落在 4% 出池口径内 → 命中", d is not None)
    d, _ = pool_gate._pick(sup, 10.45, module0.SUP_NEAR_DOWN, pool_gate.POOL_OUT_UP)
    ok("_pick 4.5% 超出 4% → 不命中", d is None)
    d, _ = pool_gate._pick(sup, 9.95, module0.SUP_NEAR_DOWN, module0.SUP_NEAR_UP)
    ok("_pick 跌破支撑 0.5% 仍算贴着", d is not None)
    d, _ = pool_gate._pick(sup, 9.85, module0.SUP_NEAR_DOWN, module0.SUP_NEAR_UP)
    ok("_pick 跌破支撑 1.5% → 太远", d is None)

    # 滞回：同一只票，3.5% 距离 —— 新来进不去，已在池留得住
    g_new = {"ok": True, "result": "ALLOW_T_CANDIDATE", "d3": None, "d4": 0.035}
    ok("3.5% 距支撑：新票不入池", not pool_gate.in_pool(g_new, was_in=False))
    ok("3.5% 距支撑：已在池内不被踢（滞回）", pool_gate.in_pool(g_new, was_in=True))

    g_far = {"ok": True, "result": "ALLOW_T_CANDIDATE", "d3": None, "d4": None}
    ok("超过 4% 后已在池也要出池", not pool_gate.in_pool(g_far, was_in=True))

    g_near = {"ok": True, "result": "ALLOW_T_CANDIDATE", "d3": 0.028, "d4": 0.028}
    ok("2.8% 距支撑：新票可入池", pool_gate.in_pool(g_near, was_in=False))

    # 数据缺失 → 维持原状（不静默丢票）
    g_na = {"ok": False, "result": "DENY_DATA"}
    ok("数据缺失时已在池的票保留", pool_gate.in_pool(g_na, was_in=True))
    ok("数据缺失时新票不入池（交给上层兜底）", not pool_gate.in_pool(g_na, was_in=False))

    # 涨跌停 / 破五不过 → 出池
    ok("涨停 → 出池",
       not pool_gate.in_pool({"ok": True, "result": "DENY_LIMIT", "d3": 0.01}, was_in=True))
    ok("破五不过 → 出池",
       not pool_gate.in_pool({"ok": True, "result": "DENY_NO_BREAK5", "d3": 0.01}, was_in=True))

    # quick() 端到端（喂数据，不出网）
    g = pool_gate.quick("600000", quote=q, hist=hist_y, fetch=False)
    ok("quick 无网络可跑通", g["ok"] is True)
    ok("quick 走的是 module0 判定",
       g["result"] in ("ALLOW_T_CANDIDATE", "DENY_NO_BREAK5", "DENY_ILLIQUID"))
    ok("quick 的 sup_near 与 module0 字段一致（布尔）", isinstance(g["sup_near"], bool))

    # 数据不足要报 ok=False
    g_bad = pool_gate.quick("600000", quote=q, hist=_daily([10.0] * 10), fetch=False)
    ok("日线不足 21 根 → ok=False", g_bad["ok"] is False)
    g_noq = pool_gate.quick("600000", quote=None, hist=hist_y, fetch=False)
    ok("没有报价 → ok=False", g_noq["ok"] is False)


# ============================================================
# 4. tier_pick
# ============================================================
def test_tier_pick():
    section("4. 漏斗决策：未平减仓留池 / 新入池限流 / 熔断退回")

    saved_fetch = quote_batch.fetch
    saved_quick = pool_gate.quick
    saved_tlog = watch.tlog_today
    saved_new = watch.TIER_NEW_PER_ROUND
    saved_unk = watch.TIER_MAX_UNKNOWN

    # 5 只票：A 够格、B 不够格、C 够格但已在池、D 有未平减仓但不够格、E 拿不到数据
    gates = {
        "000001": {"ok": True, "result": "ALLOW_T_CANDIDATE", "d3": 0.010, "d4": 0.010},
        "000002": {"ok": True, "result": "DENY_NO_BREAK5", "d3": None, "d4": None},
        "000003": {"ok": True, "result": "ALLOW_T_CANDIDATE", "d3": 0.020, "d4": 0.020},
        "000004": {"ok": True, "result": "DENY_NO_BREAK5", "d3": None, "d4": None},
        "000005": {"ok": False, "result": "DENY_DATA", "d3": None, "d4": None},
    }
    quote_batch.fetch = lambda codes, ttl=None: {c: {"price": 10.0} for c in codes}
    pool_gate.quick = lambda code, quote=None, hist=None, name=None, fetch=True: gates[code]
    watch.tlog_today = lambda uid: {"000004": [{"action": "SELL"}],          # 减了没接回
                                    "000002": [{"action": "SELL"}, {"action": "BUY"}]}
    watch.TIER_NEW_PER_ROUND = 120
    watch.TIER_MAX_UNKNOWN = 50
    watch._tier_pool.clear()

    jobs = [(c, "n" + c) for c in gates]
    picked = watch.tier_pick(jobs, uids_list=["u1"], progress=None)
    pc = [c for c, _ in picked]

    ok("够格的新票入池", "000001" in pc)
    ok("不够格的票不入池", "000002" not in pc)
    ok("数据缺失的票兜底进全量分析", "000005" in pc)
    ok("已减未接回的票即使不够格也留池（出池≠停推）", "000004" in pc)
    ok("返回顺序保持原顺序", pc == [c for c in gates if c in set(pc)])
    ok("返回带着名字", all(n == "n" + c for c, n in picked))

    # 第二轮：000003 已在池，d3 变 0.035（超 3%、未超 4%）→ 靠滞回留池
    gates["000003"] = {"ok": True, "result": "ALLOW_T_CANDIDATE",
                       "d3": None, "d4": 0.035}
    picked2 = [c for c, _ in watch.tier_pick(jobs, uids_list=["u1"])]
    ok("已在池的票 3.5% 靠滞回留住", "000003" in picked2)

    # 第三轮：涨到 4.5% → 出池
    gates["000003"] = {"ok": True, "result": "ALLOW_T_CANDIDATE",
                       "d3": None, "d4": None}
    picked3 = [c for c, _ in watch.tier_pick(jobs, uids_list=["u1"])]
    ok("超过 4% 后正常出池", "000003" not in picked3)

    # 新入池限流：10 只都够格，只放 3 只
    watch._tier_pool.clear()
    watch.TIER_NEW_PER_ROUND = 3
    gates10 = {"%06d" % i: {"ok": True, "result": "ALLOW_T_CANDIDATE",
                            "d3": 0.01 + i * 0.001, "d4": 0.01 + i * 0.001}
               for i in range(10)}
    pool_gate.quick = lambda code, quote=None, hist=None, name=None, fetch=True: gates10[code]
    watch.tlog_today = lambda uid: {}
    out = watch.tier_pick([("%06d" % i, "x") for i in range(10)], uids_list=["u1"])
    oc = [c for c, _ in out]
    ok("新入池被限流到 3 只", len(oc) == 3, extra=str(len(oc)))
    ok("优先放离支撑最近的（000000 最近）", "000000" in oc)
    st = watch.tier_report()["stat"]
    ok("统计记录了待入队", st["seen"] == 10 and st["picked"] == 3)

    # 已在池的下轮不被限流（限流只拦新入）
    watch.TIER_NEW_PER_ROUND = 120
    out2 = watch.tier_pick([("%06d" % i, "x") for i in range(10)], uids_list=["u1"])
    ok("第二轮把上一轮排队的票补进来", len(out2) == 10, extra=str(len(out2)))

    # 补摘要预算：今天还没有摘要的票，即使不够格也要补一次
    watch._tier_pool.clear()
    saved_fill = watch.TIER_FILL_PER_ROUND
    watch.TIER_FILL_PER_ROUND = 2
    gates_mix = {"%06d" % i: {"ok": True, "result": "DENY_NO_BREAK5",
                              "d3": None, "d4": None} for i in range(10)}
    pool_gate.quick = lambda code, quote=None, hist=None, name=None, fetch=True: gates_mix[code]
    out_f = watch.tier_pick([("%06d" % i, "x") for i in range(10)],
                            uids_list=["u1"], force={"%06d" % i for i in range(10)})
    ok("没摘要的票按预算补进来（不空卡）", len(out_f) == 2, extra=str(len(out_f)))
    ok("补摘要的票被标了 fill", watch.tier_report()["stat"]["fill"] == 2)
    watch.TIER_FILL_PER_ROUND = 0
    watch._tier_pool.clear()
    out_f0 = watch.tier_pick([("%06d" % i, "x") for i in range(10)],
                             uids_list=["u1"], force={"000001"})
    ok("补摘要预算为 0 时不补（可完全关闭）", len(out_f0) == 0, extra=str(len(out_f0)))
    watch.TIER_FILL_PER_ROUND = saved_fill

    # 失败率过高 → 整轮退回全量
    watch._tier_pool.clear()
    gates_bad = {"%06d" % i: {"ok": False, "result": "DENY_DATA"} for i in range(10)}
    pool_gate.quick = lambda code, quote=None, hist=None, name=None, fetch=True: gates_bad[code]
    jobs_all = [("%06d" % i, "x") for i in range(10)]
    out3 = watch.tier_pick(jobs_all, uids_list=["u1"])
    ok("拿不到日线时整轮退回全量（不冒险漏信号）", len(out3) == 10)

    # 筛查本身抛异常 → 也必须退回全量
    def boom(*a, **k):
        raise RuntimeError("模拟故障")

    pool_gate.quick = boom
    out4 = watch.tier_pick(jobs_all, uids_list=["u1"])
    ok("筛查函数抛异常时退回全量", len(out4) == 10)

    # 未平减仓识别
    watch.tlog_today = lambda uid: {
        "600000": [{"action": "SELL"}, {"action": "BUY"}],   # 已接回 → 不留
        "600001": [{"action": "SELL"}],                       # 未接回 → 留
    }
    sticky = watch._sticky_codes(["u1"])
    ok("未平减仓被正确识别", sticky == {"600001"}, extra=str(sticky))

    quote_batch.fetch = saved_fetch
    pool_gate.quick = saved_quick
    watch.tlog_today = saved_tlog
    watch.TIER_NEW_PER_ROUND = saved_new
    watch.TIER_MAX_UNKNOWN = saved_unk
    watch._tier_pool.clear()


# ============================================================
# 5. wiring
# ============================================================
def test_wiring():
    section("5. 接线：scan_tiered 走漏斗，scan 默认不变")
    called = {}
    saved_scan = watch.scan
    saved_pick = watch.tier_pick
    saved_missing = watch._codes_without_summary
    saved_apply = watch._apply_tier_meta

    def fake_scan(uids_list=None, codes_list=None, progress=None, jobs_filter=None):
        called["filter"] = jobs_filter
        if jobs_filter is not None:
            called["filtered"] = jobs_filter([("600000", "a"), ("600001", "b")])
        return {"ok": True}

    watch.scan = fake_scan
    watch.tier_pick = lambda jobs, uids_list=None, progress=None, force=None: jobs[:1]
    watch._codes_without_summary = lambda uids_list: set()
    watch._apply_tier_meta = lambda: 0
    r = watch.scan_tiered(uids_list=["u1"])
    ok("scan_tiered 传入了 jobs_filter", called.get("filter") is not None)
    ok("scan_tiered 返回 scan 的结果", r == {"ok": True})
    ok("漏斗结果被 scan 采纳", len(called.get("filtered") or []) == 1)

    watch.scan = saved_scan
    watch.tier_pick = saved_pick
    watch._codes_without_summary = saved_missing
    watch._apply_tier_meta = saved_apply
    import inspect
    sig = inspect.signature(saved_scan)
    ok("scan 的 jobs_filter 默认是 None", sig.parameters["jobs_filter"].default is None)
    ok("scan_tiered 已挂到 watch 模块", callable(getattr(watch, "scan_tiered", None)))
    ok("开关默认关闭（不启用就不改变线上行为）", watch.TIER_ON is False)


def test_tier_meta_strip():
    section("4b. 屏外票必须收掉遗留动作（安全）")

    import json as _json
    import tempfile
    tmp = tempfile.mkdtemp(prefix="tiermeta_")
    saved_store, saved_log = watch.STORE, watch.SAFETY_LOG
    watch.STORE = os.path.join(tmp, "watchlist.json")
    watch.SAFETY_LOG = os.path.join(tmp, "safety.log")

    st = {"users": {"u1": {"items": [
        {"code": "600000", "name": "有遗留卖点",
         "summary": {"price": 10.0, "t_signals": {
             "fan_sell": {"active": True, "rule": "x"},
             "fan_buy": {"active": True, "rule": "y"}}}},
        {"code": "600001", "name": "干净票",
         "summary": {"price": 20.0, "t_signals": {"fan_sell": {"active": False}}}},
        {"code": "600002", "name": "在池票",
         "summary": {"price": 30.0, "t_signals": {"fan_sell": {"active": True}}}},
    ]}}, "tlog": {}}
    with open(watch.STORE, "w", encoding="utf-8") as f:
        _json.dump(st, f, ensure_ascii=False)

    with watch._tier_lock:
        watch._tier_meta.clear()
        watch._tier_meta.update({
            "600000": {"d3": 0.058, "result": "ALLOW_T_CANDIDATE", "in_pool": False},
            "600001": {"d3": None, "result": "DENY_NO_BREAK5", "in_pool": False},
            "600002": {"d3": 0.01, "result": "ALLOW_T_CANDIDATE", "in_pool": True},
        })

    n = watch._apply_tier_meta()
    ok("写入了 gate 标记", n == 3, extra=str(n))

    st2 = watch.load_store()
    items = {it["code"]: it for it in st2["users"]["u1"]["items"]}
    ts0 = items["600000"]["summary"]["t_signals"]
    ok("屏外票的「先减」被强制收掉", ts0["fan_sell"]["active"] is False)
    ok("收掉时打了 gated 标记", ts0["fan_sell"].get("gated") is True)
    ok("屏外票的「接回」也收掉", ts0["fan_buy"]["active"] is False)
    ok("屏外票给了明确的 gate 说明", ts0.get("gate", {}).get("blocked") is True)
    ok("说明里写清离支撑多远", "5.8" in (ts0.get("gate", {}).get("head", "") +
                                     ts0.get("gate", {}).get("reason", "")))
    ok("卡片优先级改为不动作", str(ts0.get("priority", "")).startswith("⏸"))

    ok("破五不过的票说明了原因",
       "破五" in (items["600001"]["summary"]["t_signals"].get("gate", {}).get("reason", ""))
       or items["600001"]["gate"]["result"] == "DENY_NO_BREAK5")

    ts2 = items["600002"]["summary"]["t_signals"]
    ok("在池票的动作不受影响", ts2["fan_sell"]["active"] is True)
    ok("在池票标记为 in_pool", items["600002"]["gate"]["in_pool"] is True)

    ok("安全日志有记录", os.path.isfile(watch.SAFETY_LOG) and
       "TIER_OUT" in open(watch.SAFETY_LOG, encoding="utf-8").read())

    # 状态没变化时不重复落盘
    ok("状态无变化时不重复写库", watch._apply_tier_meta() == 0)

    watch.STORE, watch.SAFETY_LOG = saved_store, saved_log
    with watch._tier_lock:
        watch._tier_meta.clear()


def test_monitor_wiring():
    """盯盘进程必须真的走漏斗 —— 只定义 TIER_ON 不接线等于没做。"""
    section("6. 盯盘进程接线：开关打开才走漏斗，关着走全量")

    import watch_monitor as mon

    hits = {"scan": 0, "tiered": 0}
    saved = (watch.scan, watch.scan_tiered, watch.TIER_ON,
             watch._in_session, mon.trading_day_ok, mon.load_state)
    watch.scan = lambda **kw: hits.__setitem__("scan", hits["scan"] + 1) or \
        {"scanned": 0, "per_user": {}}
    watch.scan_tiered = lambda **kw: hits.__setitem__("tiered", hits["tiered"] + 1) or \
        {"scanned": 0, "per_user": {}}
    watch._in_session = lambda: True
    mon.trading_day_ok = lambda cache: True
    mon.load_state = lambda: {}
    try:
        watch.TIER_ON = False
        mon.cycle({})
        ok("开关关闭 → 走全量 scan", hits == {"scan": 1, "tiered": 0})

        hits.update({"scan": 0, "tiered": 0})
        watch.TIER_ON = True
        mon.cycle({})
        ok("开关打开 → 走 scan_tiered", hits == {"scan": 0, "tiered": 1})
        ok("漏斗状态被记录到日志（不抛异常）", callable(getattr(mon, "_log_tier", None)))
    finally:
        (watch.scan, watch.scan_tiered, watch.TIER_ON,
         watch._in_session, mon.trading_day_ok, mon.load_state) = saved


def main():
    print("=" * 60)
    print("两级漏斗 / 出口护栏 测试（零网络）")
    print("=" * 60)
    test_netguard()
    test_quote_batch()
    test_pool_gate()
    test_tier_pick()
    test_tier_meta_strip()
    test_wiring()
    test_monitor_wiring()
    print("\n" + "=" * 60)
    if FAIL == 0:
        print("✅ 全部 %d 项通过 · 两级漏斗与出口护栏逻辑有效" % PASS)
    else:
        print("❌ 通过 %d 项，失败 %d 项" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
