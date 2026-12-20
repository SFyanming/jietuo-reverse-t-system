# -*- coding: utf-8 -*-
"""入口筛查（两级漏斗的第一级）—— 不拉 K 线就能判「这只票够不够资格做T」。

【核心事实】
资格判定（`module0.diagnose`）真正用到的只有四样：
    ① 日线历史（算 MA5/MA20/MA60/20日低/60日低/20日均价）
    ② 今日现价   ③ 今日成交额   ④ 涨跌停价
②③④ 全部来自 `quote_batch` 的一次批量请求；① 一天只新增一根，可以长缓存。
唯一用到的 m5 是「根数够不够 60」这一个体检项 —— 用 60 行桩占位即可，
真实根数留到第二级（拉真 K 线）再验。这条等价关系已用真实行情验证：
    40 只样本，资格判定 40/40 一致、空间判定 40/40 一致
（首次验证因传 m5=None 导致全部 DENY_DATA 的假阳性，已用真实 m5 重做）。

【滞回：为什么入池 3%、出池 4%】
`module0.SUP_NEAR_UP` 是 3%。如果进出池都用 3%，价格在 3% 边界上磨的时候，
这只票会每 2 分钟进出池一次，K 线被反复拉、推送被反复触发。所以：
    不在池 → 距支撑 ≤3% 才入池
    已在池 → 距支撑 >4% 才出池
中间 1% 是缓冲带。出池后价格回落到 3% 以内会重新入池，逻辑闭环。

【不改战法】
所有判定仍然调用 `module0.diagnose` 原函数，不复制、不改写它的任何条件。
本模块只负责「把数据准备成 diagnose 需要的样子」和「按滞回决定进出池」。
"""
from __future__ import annotations

import datetime as _dt

import pandas as pd

from . import data_fetch as dt
from . import module0 as m0
from .indicators import add_all

# 与 module0 保持一致的边界（直接引用，避免两处各写一套）
SUP_NEAR_UP = m0.SUP_NEAR_UP          # 入池：现价高于支撑 3% 以内
SUP_NEAR_DOWN = m0.SUP_NEAR_DOWN      # 跌破支撑 1% 以内也算贴着
POOL_OUT_UP = 0.040                   # 出池：已在池内的票放宽到 4% 才踢出

_STUB_ROWS = 60                        # module0.MIN_BARS_5M
_stub_m5 = pd.DataFrame({
    "time": pd.to_datetime(["2026-01-01 09:35"] * _STUB_ROWS),
    "open": [0.0] * _STUB_ROWS, "high": [0.0] * _STUB_ROWS,
    "low": [0.0] * _STUB_ROWS, "close": [0.0] * _STUB_ROWS,
    "volume": [0.0] * _STUB_ROWS,
})


def stub_m5() -> pd.DataFrame:
    """给 module0 过「5 分钟根数够 60」这一关的占位数据。

    module0.diagnose 对 m5 的用法只有 `n5 = len(m5)` 一处（体检用），
    所以 60 行占位不会改变任何判定。真实根数在第二级拉真 K 线时再验。
    """
    return _stub_m5.copy()


def _quote_date(quote: dict):
    """从报价时间 `20261109150000` 里取交易日期；取不到返回 None。"""
    t = (quote or {}).get("quote_time") or ""
    if len(t) >= 8 and t[:8].isdigit():
        try:
            return _dt.date(int(t[:4]), int(t[4:6]), int(t[6:8]))
        except ValueError:
            return None
    return None


def build_daily(hist: pd.DataFrame, quote: dict) -> pd.DataFrame:
    """把「日线历史 + 今日报价」拼成 diagnose 能吃的完整日线。

    三种情况：
      · 历史最后一根就是今天 → 用报价覆盖（幂等，可反复调用）
      · 历史最后一根早于今天 → 追加今日一根
      · 历史比报价还新（极端情况）→ 原样返回
    """
    if hist is None or not len(hist):
        return hist
    df = hist.copy()
    df["time"] = pd.to_datetime(df["time"])
    qd = _quote_date(quote)
    last = df["time"].iloc[-1].date()

    row = {"time": pd.Timestamp(qd) if qd else pd.Timestamp(last),
           "open": float(quote.get("open") or 0),
           "high": float(quote.get("high") or 0),
           "low": float(quote.get("low") or 0),
           "close": float(quote.get("price") or 0),
           "volume": float(quote.get("volume") or 0)}
    if not row["high"] or row["high"] <= 0:      # 报价字段异常，不拼
        return df

    if qd is None or qd == last:
        for k in ("open", "high", "low", "close", "volume"):
            df.iloc[-1, df.columns.get_loc(k)] = row[k]
    elif qd > last:
        df = pd.concat([df, pd.DataFrame([row])], ignore_index=True)
    return df


def _pick(supports: list, price: float, lower: float, upper: float):
    """按 module0 的口径（按距现价绝对值由近到远，取第一个落进区间的）挑支撑。

    返回 (距离, 支撑dict) 或 (None, None)。距离 = 现价/支撑 - 1。
    """
    if not supports or price <= 0:
        return None, None
    for s in supports:
        sp = float(s.get("价") or 0)
        if sp <= 0:
            continue
        d = price / sp - 1.0
        if lower <= d <= upper:
            return d, s
    return None, None


def quick(code: str, quote: dict = None, hist: pd.DataFrame = None,
          name: str = None, fetch: bool = True) -> dict:
    """廉价资格筛查。返回 dict：

        ok        数据是否够用（False 时上层应退回全量分析）
        result    module0 的判定结果（ALLOW_T_CANDIDATE / DENY_*）
        sup_near  空间是否到位（3% 口径，与 module0 完全一致）
        d3 / d4   最近支撑距离（3% 口径 / 4% 口径，滞回用）
        price     用于判定的现价
    """
    out = {"code": code, "ok": False, "result": "DENY_DATA", "sup_near": False,
           "d3": None, "d4": None, "price": 0.0, "supports": [], "reasons": []}
    try:
        if quote is None and fetch:
            from . import quote_batch
            quote = quote_batch.get(code)
        if not quote:
            out["reasons"] = ["无实时报价"]
            return out
        if hist is None and fetch:
            hist = dt.fetch_daily_history(code, dt.is_index(code))
        if hist is None or len(hist) < 21:
            out["reasons"] = ["日线历史不足"]
            return out

        daily = add_all(build_daily(hist, quote))
        price = float(daily["close"].iloc[-1])
        if price <= 0:
            out["reasons"] = ["拼出的日线收盘价异常"]
            return out

        res = m0.diagnose(daily, stub_m5(), code, name or quote.get("name") or "")
        sups = res.get("supports") or []
        d3, _ = _pick(sups, price, SUP_NEAR_DOWN, SUP_NEAR_UP)
        d4, _ = _pick(sups, price, SUP_NEAR_DOWN, POOL_OUT_UP)

        out.update({"ok": True, "result": res.get("result"), "sup_near": bool(res.get("sup_near")),
                    "d3": d3, "d4": d4, "price": price,
                    "supports": sups, "reasons": res.get("reasons") or []})
        return out
    except Exception as e:                     # noqa: BLE001
        out["reasons"] = ["入口筛查异常：%r" % (e,)]
        return out


def in_pool(gate: dict, was_in: bool) -> bool:
    """根据筛查结果决定这只票本轮在不在盯盘池（含滞回与 fail-safe）。

    规则：
      · 数据不够（ok=False）→ 维持原状。已在池的继续盯，别静默丢票；
        不在池的交给上层退回全量分析（不在这里拍「不合格」）。
      · 涨跌停 → 出池（买卖都难成交，留池只会白拉行情）。
      · 破五不过 / 流动性不足 → 出池。
      · 资格成立 → 看空间：已在池用 4% 门槛，新进来用 3% 门槛。
    """
    if not gate or not gate.get("ok"):
        return bool(was_in)
    result = gate.get("result")
    if result == "DENY_LIMIT":
        return False
    if result != "ALLOW_T_CANDIDATE":
        return False
    d = gate.get("d4") if was_in else gate.get("d3")
    return d is not None
