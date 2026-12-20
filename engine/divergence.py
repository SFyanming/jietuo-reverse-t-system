# -*- coding: utf-8 -*-
"""背离检测模块 —— 底背离 / 顶背离判定规则（透明可追溯）

底背离定义（下跌段落中）：
  价格：后一个低点 < 前一个低点（创阶段新低）
  指标：后一个低点对应指标值 > 前一个低点对应指标值（不创新低）
  → MACD 看 DIF（辅看柱收敛）；KDJ 看 J 值

顶背离定义（上涨 / 反弹段落中）：
  价格：后一个高点 > 前一个高点（创阶段新高 / 反弹新高）
  指标：后一个高点对应指标值 < 前一个高点对应指标值（不创新高）
  → 顶背离是「正T卖点」「反T减仓卖点」的核心判据（反弹见顶、动量衰竭）

双背离（二次背离）：最近一段中，连续两个相邻摆动点均构成背离。
"""
import numpy as np


def find_swing_lows(lows: np.ndarray, k: int = 3):
    """摆动低点：i 满足 lows[i] 是 [i-k, i+k] 窗口最小值，且严格小于窗口两端。
    返回索引列表（升序），相邻间距过近的合并保留更低者。"""
    n = len(lows)
    raw = []
    for i in range(k, n - k):
        w = lows[i - k: i + k + 1]
        if lows[i] <= w.min() and lows[i] < lows[i - k] and lows[i] <= lows[i + k]:
            raw.append(i)
    # 合并间距 < k 的（保留更低者）
    merged = []
    for i in raw:
        if merged and i - merged[-1] < k:
            if lows[i] < lows[merged[-1]]:
                merged[-1] = i
        else:
            merged.append(i)
    return merged


def find_swing_highs(highs: np.ndarray, k: int = 3):
    """摆动高点：i 满足 highs[i] 是 [i-k, i+k] 窗口最大值，且严格大于窗口两端。
    返回索引列表（升序），相邻间距过近的合并保留更高者。"""
    n = len(highs)
    raw = []
    for i in range(k, n - k):
        w = highs[i - k: i + k + 1]
        if highs[i] >= w.max() and highs[i] > highs[i - k] and highs[i] >= highs[i + k]:
            raw.append(i)
    merged = []
    for i in raw:
        if merged and i - merged[-1] < k:
            if highs[i] > highs[merged[-1]]:
                merged[-1] = i
        else:
            merged.append(i)
    return merged


def _chain(pairs):
    """最近连续相邻摆动点对均背离的链长（[(a,b),(b,c)]→2 即双背）"""
    if not pairs:
        return 0
    c = 1
    for i in range(1, len(pairs)):
        if pairs[i][0] == pairs[i - 1][1]:
            c += 1
    return c


def detect_divergences(df, price_col="low", macd_col="dif", kdj_col="kdj_j",
                       k=3, lookback=None, min_drop_pct=0.001):
    """检测下跌段落中的底背离。

    返回 dict:
      swing_lows: [(idx, price, dif, j), ...] 最近 lookback 根内的摆动低点
      macd_pairs / kdj_pairs: 背离事件 [(i1, i2, price1, price2, v1, v2), ...]
      macd_chain / kdj_chain: 最近背离链长度（0=无背离, 1=一背, 2=双背）
    """
    lows = df[price_col].values.astype(float)
    difs = df[macd_col].values.astype(float)
    js = df[kdj_col].values.astype(float)
    n = len(df)
    start = 0 if lookback is None else max(0, n - lookback)

    sl_idx = [i for i in find_swing_lows(lows, k) if i >= start]
    lows_pts, macd_pairs, kdj_pairs = [], [], []
    for i in sl_idx:
        lows_pts.append((int(i), float(lows[i]), float(difs[i]), float(js[i])))
    for a, b in zip(sl_idx[:-1], sl_idx[1:]):
        p1, p2 = lows[a], lows[b]
        if p2 < p1 * (1 - min_drop_pct):  # 价格明显创新低
            if difs[b] > difs[a]:
                macd_pairs.append((int(a), int(b), float(p1), float(p2),
                                   float(difs[a]), float(difs[b])))
            if js[b] > js[a]:
                kdj_pairs.append((int(a), int(b), float(p1), float(p2),
                                  float(js[a]), float(js[b])))
    return {
        "swing_lows": lows_pts,
        "macd_pairs": macd_pairs,
        "kdj_pairs": kdj_pairs,
        "macd_chain": _chain(macd_pairs),
        "kdj_chain": _chain(kdj_pairs),
    }


def detect_top_divergences(df, price_col="high", macd_col="dif", kdj_col="kdj_j",
                           k=3, lookback=None, min_rise_pct=0.001):
    """检测上涨 / 反弹段落中的顶背离（价格更高、指标更低 = 动量衰竭）。

    返回 dict（与 detect_divergences 同构）:
      swing_highs: [(idx, price, dif, j), ...]
      macd_pairs / kdj_pairs: 顶背离事件 [(i1, i2, price1, price2, v1, v2), ...]
      macd_chain / kdj_chain: 顶背离链长度（0=无, 1=一背, 2=双背）
    """
    highs = df[price_col].values.astype(float)
    difs = df[macd_col].values.astype(float)
    js = df[kdj_col].values.astype(float)
    n = len(df)
    start = 0 if lookback is None else max(0, n - lookback)

    sh_idx = [i for i in find_swing_highs(highs, k) if i >= start]
    highs_pts, macd_pairs, kdj_pairs = [], [], []
    for i in sh_idx:
        highs_pts.append((int(i), float(highs[i]), float(difs[i]), float(js[i])))
    for a, b in zip(sh_idx[:-1], sh_idx[1:]):
        p1, p2 = highs[a], highs[b]
        if p2 > p1 * (1 + min_rise_pct):  # 价格明显创新高 / 反弹新高
            if difs[b] < difs[a]:
                macd_pairs.append((int(a), int(b), float(p1), float(p2),
                                   float(difs[a]), float(difs[b])))
            if js[b] < js[a]:
                kdj_pairs.append((int(a), int(b), float(p1), float(p2),
                                  float(js[a]), float(js[b])))
    return {
        "swing_highs": highs_pts,
        "macd_pairs": macd_pairs,
        "kdj_pairs": kdj_pairs,
        "macd_chain": _chain(macd_pairs),
        "kdj_chain": _chain(kdj_pairs),
    }
