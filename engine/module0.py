# -*- coding: utf-8 -*-
"""模块0：做T资格诊断 + 空间支撑判定（给模块0.1 / A / B 当最高前置）

DIAG_RESULT 取值：
    ALLOW_T_CANDIDATE  日线处在「破五」环境 + 流动性达标 + 非涨跌停 + 数据够
    DENY_NO_BREAK5     近 3 日没有收盘跌破 5 日线 —— 不在破五环境，本系统不适用
    DENY_ILLIQUID      日成交额 < 5000 万，滑点大、做T不划算
    DENY_LIMIT         当日已到涨跌停，买卖都难成交
    DENY_DATA          行情根数不足 / 价格异常

SUP_NEAR（空间到位）：现价距离最近一条支撑 -1% ~ +3%
    支撑池：日线 MA20 / MA60 / 20 日低点 / 60 日低点 / 20 日成交均价（VWAP）
    —— 上线版没有筹码分布接口，用「均线 + 波段低点 + 密集成交均价」近似筹码支撑，
       后续接真实筹码数据只需替换 _supports() 的返回。
"""
from __future__ import annotations

import numpy as np

# 空间判定参数（想调松紧改这里）
SUP_NEAR_UP = 0.030      # 现价高于支撑 3% 以内 → 仍算「贴着支撑」
SUP_NEAR_DOWN = -0.010   # 现价跌破支撑 1% 以内 → 也算贴着（刚破位的支撑）
MIN_AMOUNT = 5e7         # 日成交额 5000 万
MIN_BARS_5M = 60


def limit_pct(code: str, name: str = "") -> float:
    """涨跌停幅度：ST 5%｜创业板/科创板 20%｜北交所 30%｜其余 10%"""
    nm = (name or "").upper()
    if "ST" in nm:
        return 5.0
    if code.startswith(("300", "301", "688", "689")):
        return 20.0
    if code.startswith(("8", "4", "92")):
        return 30.0
    return 10.0


def _supports(daily) -> list:
    """返回支撑位列表 [{名, 价, 距现价%}]，按距离由近到远"""
    close = daily["close"].values.astype(float)
    vol = daily["volume"].values.astype(float)
    price = float(close[-1])
    if price <= 0:
        return []

    def _ma(n):
        return float(np.mean(close[-n:])) if len(close) >= min(n, 5) else None

    out = []
    ma20, ma60 = _ma(20), _ma(60)
    if ma20:
        out.append({"名": "MA20", "价": round(ma20, 2)})
    if ma60:
        out.append({"名": "MA60", "价": round(ma60, 2)})
    lows = daily["low"].values.astype(float)
    for n, nm in ((20, "20日低点"), (60, "60日低点")):
        if len(lows) >= min(n, 10):
            out.append({"名": nm, "价": round(float(np.min(lows[-n:])), 2)})
    # 20 日成交均价（近似筹码密集区中心）
    if len(vol) >= 20 and float(np.sum(vol[-20:])) > 0:
        vwap = float(np.sum(close[-20:] * vol[-20:]) / np.sum(vol[-20:]))
        out.append({"名": "20日均价", "价": round(vwap, 2)})

    for s in out:
        s["距现价%"] = round((price / s["价"] - 1) * 100, 2) if s["价"] else None
    out = [s for s in out if s["价"]]
    out.sort(key=lambda x: abs(x["距现价%"] or 99))
    return out


def diagnose(daily, m5, code: str = "", name: str = "") -> dict:
    """模块0 主函数：资格 + 空间"""
    close = daily["close"].values.astype(float) if daily is not None else np.array([])
    price = float(close[-1]) if len(close) else 0.0
    n5 = len(m5) if m5 is not None else 0
    bars_d = len(close)

    # ---- 数据体检 ----
    if price <= 0 or bars_d < 21 or n5 < MIN_BARS_5M:
        return {"result": "DENY_DATA", "sup_near": False, "supports": [],
                "amount": 0.0, "liquid": False, "limit": False,
                "reasons": ["行情根数不足或价格异常，先刷新数据"]}

    # ---- 流动性：日成交额（腾讯日线 volume 单位=手，1手=100股）----
    amount = float(daily["volume"].values[-1]) * 100 * price
    liquid = amount >= MIN_AMOUNT

    # ---- 涨跌停 ----
    prev_close = float(close[-2]) if len(close) >= 2 else price
    pct = (price / prev_close - 1) * 100 if prev_close else 0.0
    lp = limit_pct(code, name)
    is_limit = abs(pct) >= lp - 0.2

    # ---- 破五前提 ----
    ma5 = daily["ma5"].values.astype(float) if "ma5" in daily else np.array([])
    broke_recent = bool(np.any(close[-3:] < ma5[-3:])) if len(ma5) >= 3 else False

    # ---- 空间：距最近支撑 ----
    sups = _supports(daily)
    near = None
    for s in sups:
        d = (price / s["价"] - 1) if s["价"] else 99
        if SUP_NEAR_DOWN <= d <= SUP_NEAR_UP:
            near = dict(s, 距现价=round(d * 100, 2))
            break
    sup_near = near is not None

    reasons = []
    if not broke_recent:
        result = "DENY_NO_BREAK5"
        reasons.append("近 3 日没有收盘跌破 5 日线——不是破五环境，本系统不适用")
    elif not liquid:
        result = "DENY_ILLIQUID"
        reasons.append("日成交额 %.2f 亿 < 0.5 亿——做T滑点大，不划算" % (amount / 1e8))
    elif is_limit:
        result = "DENY_LIMIT"
        reasons.append("当日涨跌幅 %.2f%%，已触及 %.0f%% 涨跌停——买卖都难成交" % (pct, lp))
    else:
        result = "ALLOW_T_CANDIDATE"
        reasons.append("破五环境成立 + 成交额 %.2f 亿 + 未涨跌停" % (amount / 1e8))

    return {
        "result": result,
        "sup_near": sup_near,
        "support": near,
        "supports": sups,
        "amount": round(amount, 0),
        "liquid": bool(liquid),
        "limit": bool(is_limit),
        "limit_pct": lp,
        "day_pct": round(pct, 2),
        "price": round(price, 2),
        "prev_close": round(prev_close, 2),
        "reasons": reasons,
    }
