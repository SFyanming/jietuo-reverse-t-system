# -*- coding: utf-8 -*-
"""技术指标计算模块 —— 全部为通达信口径，每个数字可追溯

MACD:  EMA12/EMA26 → DIF=EMA12-EMA26, DEA=EMA(DIF,9), 柱=2*(DIF-DEA)
KDJ:   RSV=(C-L9)/(H9-L9)*100, K=SMA(RSV,3,1), D=SMA(K,3,1), J=3K-2D
MA:    普通简单移动平均
"""
import numpy as np
import pandas as pd


def ema(series: pd.Series, n: int) -> pd.Series:
    return series.ewm(span=n, adjust=False).mean()


def sma_cn(series: pd.Series, n: int, m: int) -> pd.Series:
    """通达信 SMA(X,N,M): Y = (M*X + (N-M)*Y') / N"""
    out = np.zeros(len(series))
    s = series.values.astype(float)
    for i in range(len(s)):
        out[i] = (m * s[i] + (n - m) * out[i - 1]) / n if i > 0 else s[i]
    return pd.Series(out, index=series.index)


def macd(close: pd.Series):
    dif = ema(close, 12) - ema(close, 26)
    dea = ema(dif, 9)
    bar = 2 * (dif - dea)
    return dif, dea, bar


def kdj(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 9):
    ln = low.rolling(n, min_periods=1).min()
    hn = high.rolling(n, min_periods=1).max()
    rsv = (close - ln) / (hn - ln).replace(0, np.nan) * 100
    rsv = rsv.fillna(50.0)
    k = sma_cn(rsv, 3, 1)
    d = sma_cn(k, 3, 1)
    j = 3 * k - 2 * d
    return k, d, j


def ma(series: pd.Series, n: int) -> pd.Series:
    return series.rolling(n, min_periods=1).mean()


def add_all(df: pd.DataFrame) -> pd.DataFrame:
    """输入需含 open/high/low/close/volume 列，就地追加指标列"""
    df = df.copy()
    dif, dea, bar = macd(df["close"])
    df["dif"], df["dea"], df["bar"] = dif, dea, bar
    k, d, j = kdj(df["high"], df["low"], df["close"])
    df["kdj_k"], df["kdj_d"], df["kdj_j"] = k, d, j
    df["ma5"] = ma(df["close"], 5)
    df["ma20"] = ma(df["close"], 20)
    return df
