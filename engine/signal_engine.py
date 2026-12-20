# -*- coding: utf-8 -*-
"""解套做T信号引擎 —— 严格对应彦明老师「破五反五 + 多周期背离做正T」理论

判定链（与课件/视频一一对应，每项输出均有数据依据）：
  ① 前提（日K级）：下跌过程中有效击穿 5 日均线（破五）
  ② 5分钟级：下跌段落 MACD 底背离，要求出现 二次背离（双背）；KDJ 背离为补偿判据
     —— 部分个股 MACD 不出 2 背但 KDJ 出背离，同样可把握
  ③ 15分钟级：5 分钟背离打出后，15 分钟 KDJ / MACD 金叉 = 最佳切入点
  ④ 1分钟级：辅助，看 MACD 背离（1背/2背）
  ⑤ 5分钟级：KDJ 金叉 + 有效站上 MA20（强势股可直接给一波行情）
  ⑥ 买入后：量能延续性评估（近 5 根均量 / 前 20 根均量）
  延展：15分钟背离→看30分钟金叉；日线级别 2~3 次底背离 = 中期底部信号
"""
import json
import numpy as np
import pandas as pd

from . import indicators as ind
from . import data_fetch as dt
from .divergence import detect_divergences, detect_top_divergences

# ---------------- 评分表（透明，逐项可追溯） ----------------
W = {
    "macd2_5m": 40, "macd1_5m": 25,     # 5分钟 MACD 双背 / 一背
    "kdj2_5m": 25, "kdj1_5m": 15,       # 5分钟 KDJ 双背 / 一背（背离合计封顶45）
    "gc15_kdj": 20, "gc15_macd": 10,    # 15分钟 KDJ 金叉 / MACD 金叉（金叉合计封顶30）
    "ma20_5m": 15,                       # 5分钟有效站上 MA20
    "div_1m": 10,                        # 1分钟 MACD 背离
    "vol_ok": 5,                         # 量能配合
}


def _latest_cross(df, fast, slow, n=4):
    """最近 n 根内 fast 是否上穿 slow（金叉）"""
    f, s = df[fast].values, df[slow].values
    for i in range(max(1, len(df) - n), len(df)):
        if f[i - 1] <= s[i - 1] and f[i] > s[i]:
            return True, int(i)
    return False, None


def _latest_death(df, fast, slow, n=4):
    """最近 n 根内 fast 是否下穿 slow（死叉）—— 与 _latest_cross 镜像"""
    f, s = df[fast].values, df[slow].values
    for i in range(max(1, len(df) - n), len(df)):
        if f[i - 1] >= s[i - 1] and f[i] < s[i]:
            return True, int(i)
    return False, None


def _analyze_tf(df, lookback, k=3):
    """单周期：加指标 + 背离检测"""
    df = ind.add_all(df)
    div = detect_divergences(df, k=k, lookback=lookback)
    return df, div


def analyze(code: str, name: str = None, risk: str = "standard", cost: float = None) -> dict:
    """name 可外部传入（观察池批量扫描时复用已存名称，省一次接口请求；
    评分逻辑与不传名称时完全一致）"""
    code, is_idx = dt.normalize_code(code)
    if code is None:
        raise ValueError("请输入 6 位代码，如 600519 / 999999")
    if not name:
        name = dt.fetch_name(code, is_idx)

    daily = dt.fetch_daily(code, is_idx)
    m1 = dt.fetch_minute(code, is_idx, "1")
    m5 = dt.fetch_minute(code, is_idx, "5")
    m15 = dt.fetch_minute(code, is_idx, "15")
    m30 = dt.fetch_minute(code, is_idx, "30")

    out = {"code": code, "name": name, "is_index": is_idx,
           "last_time": str(m5["time"].iloc[-1])}

    # ---------- ① 日线破五前提 ----------
    daily = ind.add_all(daily)
    daily["ma10"] = daily["close"].rolling(10, min_periods=1).mean()
    d = daily.iloc[-1]
    below_today = d["close"] < d["ma5"]
    broke_recent = bool((daily["close"] < daily["ma5"]).tail(3).any())
    # 破五反五：近 3 日内曾收在 MA5 下方，当前价重新回到 MA5 附近/上方
    prev_below = bool((daily["close"] < daily["ma5"]).tail(4).head(3).any())
    fan5_now = d["close"] >= d["ma5"]
    # 日线量比（放量大跌判据）：当日量 / 近5日均量
    d_vol_ratio = float(daily["volume"].iloc[-1] /
                        max(1e-9, daily["volume"].rolling(5).mean().iloc[-1]))
    # 反五失败：近10日曾出现收盘≥MA5（一度反五），但当前又跌回5日线下方
    recent_reclaim = bool((daily["close"][-10:] >= daily["ma5"][-10:]).any())
    fan5_failed = bool(broke_recent and below_today and recent_reclaim)
    out["daily"] = {
        "close": round(float(d["close"]), 2), "ma5": round(float(d["ma5"]), 2),
        "ma10": round(float(d["ma10"]), 2),
        "below_ma5_now": bool(below_today), "broke_recent": broke_recent,
        "fan5_now": bool(fan5_now), "fan5_failed": bool(fan5_failed),
        "vol_ratio": round(d_vol_ratio, 2),
        "premise_ok": bool(broke_recent),
        "desc": (f"收盘 {d['close']:.2f} / 5日线 {d['ma5']:.2f} / 10日线 {d['ma10']:.2f}，"
                 + ("当前处于5日线下方（下跌破五环境中）" if below_today
                    else ("破五后已反五（重新站回5日线上方）" if prev_below and fan5_now
                          else "当前在5日线上方"))),
        "daily_tail": daily.tail(60).reset_index(drop=True),
    }

    # ---------- ② 5分钟：MACD + KDJ 底背离 / 顶背离（看最近约 6 个交易日 ≈ 290 根） ----------
    df5, div5 = _analyze_tf(m5, lookback=290, k=3)
    top5 = detect_top_divergences(df5, k=3, lookback=290)
    macd_chain, kdj_chain = div5["macd_chain"], div5["kdj_chain"]
    out["m5"] = {
        "macd_chain": macd_chain, "kdj_chain": kdj_chain,
        "top_macd_chain": top5["macd_chain"], "top_kdj_chain": top5["kdj_chain"],
        "pairs": div5, "top": top5, "df": df5,
    }

    # ---------- ③ 15分钟：金叉 + 底背离 / 顶背离 ----------
    df15, div15 = _analyze_tf(m15, lookback=180, k=3)
    top15 = detect_top_divergences(df15, k=3, lookback=180)
    gc_kdj, i_kdj = _latest_cross(df15, "kdj_k", "kdj_d", n=4)
    gc_macd, i_macd = _latest_cross(df15, "dif", "dea", n=4)
    dc_kdj, _ = _latest_death(df15, "kdj_k", "kdj_d", n=4)
    dc_macd, _ = _latest_death(df15, "dif", "dea", n=4)
    out["m15"] = {
        "gc_kdj": gc_kdj, "gc_macd": gc_macd,
        "dc_kdj": dc_kdj, "dc_macd": dc_macd,
        "gc_kdj_idx": i_kdj, "gc_macd_idx": i_macd,
        "macd_chain": div15["macd_chain"], "kdj_chain": div15["kdj_chain"],
        "top_macd_chain": top15["macd_chain"], "top_kdj_chain": top15["kdj_chain"],
        "pairs": div15, "top": top15, "df": df15,
    }

    # ---------- ④ 1分钟 MACD 背离（辅助） ----------
    df1, div1 = _analyze_tf(m1, lookback=240, k=5)
    out["m1"] = {"macd_chain": div1["macd_chain"], "kdj_chain": div1["kdj_chain"],
                 "pairs": div1, "df": df1}

    # ---------- ⑤ 5分钟 MA20 ----------
    c5 = df5["close"].values
    ma20 = df5["ma20"].values
    above_now = bool(c5[-1] > ma20[-1])
    cross_up = False
    for i in range(max(1, len(c5) - 16), len(c5)):
        if c5[i - 1] <= ma20[i - 1] and c5[i] > ma20[i]:
            cross_up = True
            break
    out["ma20_5m"] = {"above_now": above_now, "cross_up_recent": cross_up,
                      "ma20_now": round(float(ma20[-1]), 2),
                      "ok": above_now or cross_up}

    # ---------- ⑥ 量能延续 ----------
    vol = df5["volume"].values.astype(float)
    vol_ratio = float(np.mean(vol[-5:]) / max(1e-9, np.mean(vol[-25:-5])))
    out["volume"] = {"ratio": round(vol_ratio, 2), "ok": vol_ratio >= 1.2}

    # ---------- 延展：15分背离 → 30分金叉；日线多背离 = 中期底部 ----------
    df30, div30 = _analyze_tf(m30, lookback=150, k=3)
    gc30_kdj, _ = _latest_cross(df30, "kdj_k", "kdj_d", n=4)
    gc30_macd, _ = _latest_cross(df30, "dif", "dea", n=4)
    out["m30"] = {"gc_kdj": gc30_kdj, "gc_macd": gc30_macd,
                  "macd_chain": div30["macd_chain"], "kdj_chain": div30["kdj_chain"],
                  "pairs": div30, "df": df30}
    # 日线底背离（收盘 vs DIF）
    dlows = find_daily_div(daily)
    out["daily_div"] = dlows

    # ================= 评分 =================
    items, score = [], 0.0
    premise = out["daily"]["premise_ok"]
    if not premise:
        items.append({"name": "日线破五前提", "ok": False, "pts": 0,
                      "detail": "近3日未出现收盘跌破5日均线——本系统仅适用于「下跌破五」环境，当前不满足，信号仅供参考"})
    else:
        items.append({"name": "日线破五前提", "ok": True, "pts": 0,
                      "detail": out["daily"]["desc"]})

    def _chain_pts(chain, w2, w1, label, evidence):
        nonlocal score
        if chain >= 2:
            p = w2
        elif chain == 1:
            p = w1
        else:
            p = 0
        score += p
        items.append({"name": label, "ok": chain >= 1, "pts": p, "detail": evidence})
        return p

    # 5分钟背离（MACD/KDJ 合计封顶 45）
    before = score
    _chain_pts(macd_chain, W["macd2_5m"], W["macd1_5m"], "5分钟 MACD 背离",
               _chain_desc("MACD·DIF", div5["macd_pairs"], df5))
    _chain_pts(kdj_chain, W["kdj2_5m"], W["kdj1_5m"], "5分钟 KDJ 背离",
               _chain_desc("KDJ·J", div5["kdj_pairs"], df5))
    score = min(score, before + 45)

    # 15分钟金叉（合计封顶 30）
    before = score
    if gc_kdj:
        score += W["gc15_kdj"]
        items.append({"name": "15分钟 KDJ 金叉", "ok": True, "pts": W["gc15_kdj"],
                      "detail": f"K 上穿 D（最近 4 根 15 分钟 K 线内）"})
    else:
        items.append({"name": "15分钟 KDJ 金叉", "ok": False, "pts": 0,
                      "detail": "最近 4 根 15 分钟 K 线内未见 K 上穿 D，等待金叉出现"})
    if gc_macd:
        score += W["gc15_macd"]
        items.append({"name": "15分钟 MACD 金叉", "ok": True, "pts": W["gc15_macd"],
                      "detail": "DIF 上穿 DEA（最近 4 根 15 分钟 K 线内）"})
    else:
        items.append({"name": "15分钟 MACD 金叉", "ok": False, "pts": 0,
                      "detail": "最近 4 根 15 分钟 K 线内未见 DIF 上穿 DEA"})
    score = min(score, before + 30)

    # 5分钟 MA20
    if out["ma20_5m"]["ok"]:
        score += W["ma20_5m"]
        items.append({"name": "5分钟站上 MA20", "ok": True, "pts": W["ma20_5m"],
                      "detail": f"现价 {'位于' if above_now else '刚上穿'} 20均线 {out['ma20_5m']['ma20_now']:.2f} 上方（近16根内确认）"})
    else:
        items.append({"name": "5分钟站上 MA20", "ok": False, "pts": 0,
                      "detail": f"现价仍在 5 分钟 20 均线 {out['ma20_5m']['ma20_now']:.2f} 下方，未有效站上"})

    # 1分钟背离
    if div1["macd_chain"] >= 1:
        score += W["div_1m"]
        items.append({"name": "1分钟 MACD 背离", "ok": True, "pts": W["div_1m"],
                      "detail": f"1 分钟级别出现 {'双' if div1['macd_chain']>=2 else ''}背离（辅助确认小级别止跌）"})
    else:
        items.append({"name": "1分钟 MACD 背离", "ok": False, "pts": 0,
                      "detail": "1 分钟级别未检出 MACD 底背离（辅助项，可缺）"})

    # 量能
    if out["volume"]["ok"]:
        score += W["vol_ok"]
        items.append({"name": "量能配合", "ok": True, "pts": W["vol_ok"],
                      "detail": f"近5根5分钟均量 / 前20根均量 = {out['volume']['ratio']}（≥1.2 视为有延续性）"})
    else:
        items.append({"name": "量能配合", "ok": False, "pts": 0,
                      "detail": f"量比 {out['volume']['ratio']} < 1.2——买入后若量能跟不上，谨防再次回落"})

    score = int(min(100, round(score)))
    out["score"] = score
    out["items"] = items

    # ================= 提醒等级 =================
    if not premise:
        level, action = "D", "非破五下跌环境"
        out["alert"] = "⚪ 暂无做T前提：当前未处于「跌破5日线」的下跌环境，本系统不触发做T提醒"
    else:
        strongest = max(macd_chain, kdj_chain)
        if score >= 70 and strongest >= 2 and (gc_kdj or gc_macd):
            level, action = "A", "🚨 做T强信号：5分钟双背离 + 15分钟金叉已打出，最佳切入窗口"
        elif score >= 55:
            level, action = "B", "⭐ 做T关注：背离/金叉部分到位，逼近最佳切入点"
        elif strongest >= 1 or score >= 30:
            level, action = "C", "👀 背离萌芽：已出现背离苗头，15分钟金叉未出——挂好观察，不抢跑"
        else:
            level, action = "D", "⚪ 暂无信号：破五环境中但尚未打出背离，继续等，不盲目割肉"
    out["level"] = level
    out["action"] = action
    # ================= 四类 T 信号（正T卖点 / 反T买卖点 / 强制止损） =================
    out["t_signals"] = build_t_signals(out, risk, cost)
    return out


# 风险档预设（模块级唯一真源：引擎/接口/前端/推送都读这一份，避免阈值各写一份后漂移）
# 保守=紧（早提醒、阈值小）；激进=松（晚提醒、阈值大）
# cost_sl_drop = 相对【持仓成本】的浮亏止损线（5% / 8% / 12%）—— 学员口中的「止损」
# sl_day_drop  = 【单日跌幅】日内暴跌预警线（3% / 5% / 7%）—— 旧值 8/12% 贴近跌停，几乎不触发
RISK_PRESETS = {
    "conservative": {"label": "保守", "cost_sl_drop": -0.05, "sl_day_drop": -0.03,
                     "sl_vol_ratio": 1.5, "zs_rebound": 0.015},
    "standard":     {"label": "标准", "cost_sl_drop": -0.08, "sl_day_drop": -0.05,
                     "sl_vol_ratio": 1.8, "zs_rebound": 0.020},
    "aggressive":   {"label": "激进", "cost_sl_drop": -0.12, "sl_day_drop": -0.07,
                     "sl_vol_ratio": 2.2, "zs_rebound": 0.030},
}


def build_t_signals(out: dict, risk: str = "standard", cost: float = None) -> dict:
    """做T信号 + 三类严格分开的「离场」信号，条件可计算、不随意给信号。

    三类口径互不混淆（学员反馈：大家说的止损是「持仓亏了多少」，不是「今天跌了多少」）：
      ① cost_stop  持仓止损：按学员【持仓成本】算浮亏，亏到档位线才提醒（真正的止损）
      ② stop_loss  技术离场：趋势破位(SL1-3) + 日内暴跌预警(SL4)，与个人成本价无关
      ③ 其余四类做T动作：反T卖 / 正T卖 / 反T买 / 正T低吸
    优先级：持仓止损 > 技术离场 > 反T卖点 > 正T卖点 > 反T买点 > 正T低吸。
    risk 缩放持仓止损线、日内暴跌阈值、量比与达标价差；
    cost 为学员自填持仓成本（分批买入的加权均价；未填不算持仓止损）。"""
    preset = RISK_PRESETS.get(risk, RISK_PRESETS["standard"])
    d = out["daily"]
    m5 = out["m5"]
    m15 = out["m15"]
    score = out.get("score", 0)

    # ---- 派生量 ----
    df5 = m5.get("df")
    dtail = d.get("daily_tail")
    try:
        recent_low_5m = float(min(df5["close"].tail(30).values)) if df5 is not None else 0.0
        close_now = float(d["close"])
        rebound_pct = (close_now - recent_low_5m) / max(1e-9, recent_low_5m) if recent_low_5m else 0.0
    except Exception:
        recent_low_5m, rebound_pct = 0.0, 0.0
    try:
        prev_close = float(dtail["close"].iloc[-2]) if dtail is not None and len(dtail) >= 2 else None
        day_drop = (close_now - prev_close) / max(1e-9, prev_close) if prev_close else 0.0
    except Exception:
        day_drop = 0.0
    try:
        low20 = float(min(dtail["close"].tail(20).values)) if dtail is not None else 0.0
    except Exception:
        low20 = 0.0

    vol_ok_5m = bool(out.get("volume", {}).get("ok", False))
    ma20_above = bool(out.get("ma20_5m", {}).get("above_now", False))

    # 破五/被套环境
    trapped = bool(d.get("below_ma5_now") or d.get("broke_recent"))
    # 买点共用判据（正T买 / 反T买接回 同源）
    m5_strongest = max(m5.get("macd_chain", 0), m5.get("kdj_chain", 0))
    buy_ready = bool(d.get("broke_recent") and score >= 70 and m5_strongest >= 2
                     and (m15.get("gc_kdj") or m15.get("gc_macd")))

    # ========== ① 持仓止损：按学员【持仓成本】算浮亏，这才是学员口中的「止损」 ==========
    # 与「单日跌幅」彻底分开：阴跌累计亏 8% 一样触发，必须等跌到 8% 当天跌 8% 才响。
    cost_val = None
    try:
        if cost not in (None, "", 0, "0"):
            c = float(cost)
            if 0 < c <= 100000:
                cost_val = c
    except (TypeError, ValueError):
        cost_val = None
    cost_pnl = (close_now - cost_val) / cost_val if cost_val else None
    cost_hit = bool(cost_val and cost_pnl is not None
                    and cost_pnl <= preset["cost_sl_drop"])
    cost_stop = {
        "active": cost_hit,
        "level": "A" if cost_hit else "D",
        "has_cost": bool(cost_val),
        "cost": cost_val,
        "price": close_now,
        "pnl_pct": round(cost_pnl * 100, 2) if cost_pnl is not None else None,
        "stop_line": round(abs(preset["cost_sl_drop"]) * 100, 1),
        "triggers": ([f"持仓浮亏 {abs(cost_pnl) * 100:.1f}%（成本 {cost_val:.2f} → 现价 {close_now:.2f}）"]
                     if cost_val else []),
        "reasons": ([f"按你填的持仓成本 {cost_val:.2f} 元算，现价 {close_now:.2f} 元，"
                    f"累计浮亏 {abs(cost_pnl) * 100:.1f}%，已达你设的 "
                    f"{abs(preset['cost_sl_drop']) * 100:.0f}% 止损线。与今天跌了多少无关。"]
                   if cost_val else []),
        "rule": "持仓止损按【持仓成本】算浮亏，达到止损线就按纪律减/清，不加仓摊平、不硬扛；"
                "没填持仓成本的票系统算不出来，页面会提示补填。今日提醒一次，不重复轰炸。",
    }

    # ========== ② 技术离场：趋势破位(SL1-3) + 日内暴跌预警(SL4)，与成本价无关 ==========
    sl = []
    if d.get("below_ma5_now") and d.get("close", 0) < d.get("ma10", 1e9) and d.get("vol_ratio", 0) >= preset["sl_vol_ratio"]:
        sl.append(("SL1 放量大跌破位（趋势破位）",
                   f"收盘同时压在5日线、10日线下方且量比≥{preset['sl_vol_ratio']}——主跌段、趋势破坏，禁止补仓，必须减/清"))
    if d.get("fan5_failed") and close_now <= low20:
        sl.append(("SL2 反五失败创新低（趋势破位）",
                   "破五后曾反五站回5日线，又跌回5日线下并创20日新低——反弹失败、弱势确认，必须走"))
    if (m15.get("top_macd_chain", 0) >= 1 or m15.get("top_kdj_chain", 0) >= 1) and (m15.get("dc_kdj") or m15.get("dc_macd")):
        sl.append(("SL3 反抽顶背离死叉（趋势破位）",
                   "下跌途中的反抽出现15分钟顶背离且死叉——反抽结束、继续下，持仓必须减，不可恋战"))
    if day_drop <= preset["sl_day_drop"]:
        sl.append(("SL4 日内暴跌预警（非成本止损）",
                   f"最新价较【昨收】单日跌幅 {day_drop * 100:.1f}%（≥{abs(preset['sl_day_drop']) * 100:.0f}%）——"
                   f"突发系统性/主跌风险，先减后等；注意这是『今天比昨天跌了多少』，不是你从成本价亏了多少"))
    stop_loss = {
        "active": len(sl) > 0,
        "level": "A" if sl else "D",
        "label": "技术离场（趋势破位 / 日内暴跌）",
        "triggers": [n for n, _ in sl],
        "reasons": [r for _, r in sl],
        "rule": "这一组只看K线破位形态与今日单日跌幅，与你的持仓成本无关；"
                "按成本价算的『持仓止损』是另一条独立信号。任一成立先控风险，其他做T动作让路。",
    }

    # ========== 反T卖点（被套减仓 / 先卖，跌前先走）==========
    top15 = (m15.get("top_macd_chain", 0) >= 1 or m15.get("top_kdj_chain", 0) >= 1)
    dc15 = bool(m15.get("dc_kdj") or m15.get("dc_macd"))
    top5 = (m5.get("top_macd_chain", 0) >= 1 or m5.get("top_kdj_chain", 0) >= 1)
    fs = []
    if top15 and dc15:
        fs.append(("反抽顶背离死叉", "15分钟顶背离+死叉，反抽结束，先减"))
    if d.get("fan5_failed"):
        fs.append(("反五失败", "反弹未能站回5日线再度回落，弱反抽，减仓等待"))
    if top5 and (not ma20_above):
        fs.append(("5分钟反弹不过MA20", "小级别反弹出现顶背离且未站上5分钟MA20，上攻乏力"))
    if top5 and (not vol_ok_5m):
        fs.append(("反弹缩量", "反弹中5分钟量能不济（近5均量<前20均量），无量难持续"))
    fan_sell = {
        "active": trapped and (
            (top15 and dc15)
            or d.get("fan5_failed")
            or (top5 and (not ma20_above) and (not vol_ok_5m))
        ),
        "level": "A" if (top15 and dc15) else ("B" if (d.get("fan5_failed") or (top5 and (not ma20_above) and (not vol_ok_5m))) else "C"),
        "triggers": [n for n, _ in fs],
        "reasons": [r for _, r in fs],
        "rule": "被套持仓出现反抽末端信号时先减/清，跌下来再接回——反T核心是『先卖后买』降仓位降风险，不等背离硬扛。",
    }

    # ========== 正T卖点（低吸后 T出加仓部分）==========
    zs = []
    if ma20_above or d.get("fan5_now"):
        zs.append(("反弹至短期压力", "5分钟价格回到MA20上方或日线已反五站回5日线，反弹到位，T出加仓部分"))
    if top15:
        zs.append(("15分钟顶背离", "反弹末端出现15分钟顶背离，T出"))
    if rebound_pct >= preset["zs_rebound"]:
        zs.append(("达标价差", f"自5分钟近期低点反弹已≥{rebound_pct * 100:.1f}%（目标≥{preset['zs_rebound'] * 100:.1f}%），T出锁定"))
    if not vol_ok_5m:
        zs.append(("反弹缩量", "反弹中量能不济，上攻无力，T出"))
    zheng_sell = {
        "active": bool(trapped and zs and (ma20_above or d.get("fan5_now") or top15 or rebound_pct >= preset["zs_rebound"])),
        "level": "A" if (ma20_above or d.get("fan5_now") or top15) else ("B" if rebound_pct >= 0.02 else "C"),
        "triggers": [n for n, _ in zs],
        "reasons": [r for _, r in zs],
        "rule": "正T『先买后卖』：低吸加仓后，反弹至压力/顶背离/达标价差即T出同等数量，只降成本不丢筹码；未破位不丢底仓。",
    }

    # ========== 反T买点（接回）==========
    fan_buy = {
        "active": bool(buy_ready),
        "level": "A" if buy_ready else "D",
        "triggers": ["底背离双背", "15分钟金叉", "评分≥70"] if buy_ready else [],
        "reasons": ["5分钟MACD/KDJ双背离 + 15分钟金叉 + 评分≥70，与正T买点同源——此前反T卖出的，现在可等量接回"] if buy_ready else [],
        "rule": "反T『先卖后买』：之前高位减的仓，跌下来再次出现底背离+金叉即接回，完成一轮高抛低吸。",
    }

    # ========== 综合优先级动作 ==========
    if cost_stop["active"]:
        priority = ("🚨 持仓止损：按你的持仓成本已亏到止损线，先按纪律减/清，"
                    "其他做T动作一律让路")
    elif stop_loss["active"]:
        priority = "⚠️ 技术离场：趋势破位或日内暴跌预警，先控风险，其他做T动作让路（与成本价无关）"
    elif fan_sell["active"]:
        priority = "🔴 反T减仓：被套持仓先减/清，等更低接回"
    elif zheng_sell["active"]:
        priority = "🟢 正T T出：低吸加仓部分可T出，锁定价差"
    elif fan_buy["active"]:
        priority = "🟢 反T接回 / 正T低吸：出现买点，可低吸或接回"
    else:
        priority = "⚪ 无明确T动作：持有观望，按纪律等信号"

    return {
        "risk": risk,
        "risk_label": preset["label"],
        "preset": preset,
        "cost_stop": cost_stop,
        "stop_loss": stop_loss,
        "fan_sell": fan_sell,
        "zheng_sell": zheng_sell,
        "fan_buy": fan_buy,
        "priority": priority,
        "buy_ready": bool(buy_ready),
        "trapped": trapped,
    }


def _chain_desc(ind_name, pairs, df):
    if not pairs:
        return f"5分钟级别未检出 {ind_name} 底背离"
    parts = []
    for (i1, i2, p1, p2, v1, v2) in pairs[-2:]:
        parts.append(f"{df['time'].iloc[i1].strftime('%m-%d %H:%M')} 低点 {p1:.2f}→"
                     f"{df['time'].iloc[i2].strftime('%m-%d %H:%M')} 新低 {p2:.2f}，"
                     f"{ind_name} {v1:.3f}→{v2:.3f} 抬升")
    return "；".join(parts)


def find_daily_div(daily: pd.DataFrame) -> int:
    """日线级别底背离次数（收盘价新低、DIF 抬升）——中期底部延展判据"""
    div = detect_divergences(daily, price_col="close", macd_col="dif",
                             kdj_col="kdj_j", k=5, lookback=None)
    return div["macd_chain"]


# ---------------- 序列化（供前端画图） ----------------
def df_to_chart(df: pd.DataFrame, ma20=False, ma5=False) -> list:
    rows = []
    for _, r in df.iterrows():
        row = [r["time"].strftime("%m-%d %H:%M"), round(float(r["open"]), 2),
               round(float(r["close"]), 2), round(float(r["low"]), 2),
               round(float(r["high"]), 2), float(r["volume"])]
        if ma20:
            row.append(round(float(r["ma20"]), 2))
        if ma5:
            row.append(round(float(r["ma5"]), 2))
        rows.append(row)
    return rows


def pack_result(res: dict) -> dict:
    """压缩为前端 JSON：图上只画最近一段，背离点标记"""
    def trim(df, n=260):
        return df.tail(n).reset_index(drop=True)

    def mark_pairs(pairs, df, offset):
        marks = []
        for (i1, i2, p1, p2, v1, v2) in pairs:
            if i2 < offset:
                continue
            marks.append({"t1": df['time'].iloc[i1].strftime('%m-%d %H:%M'),
                          "t2": df['time'].iloc[i2].strftime('%m-%d %H:%M'),
                          "p1": round(p1, 2), "p2": round(p2, 2),
                          "v1": round(v1, 3), "v2": round(v2, 3)})
        return marks

    m5o = max(0, len(res["m5"]["df"]) - 260)
    m15o = max(0, len(res["m15"]["df"]) - 200)
    m1o = max(0, len(res["m1"]["df"]) - 240)
    m30o = max(0, len(res["m30"]["df"]) - 160)

    data = {
        "code": res["code"], "name": res["name"], "score": res["score"],
        "level": res["level"], "action": res["action"],
        "last_time": res["last_time"],
        "daily": {"desc": res["daily"]["desc"],
                  "premise_ok": res["daily"]["premise_ok"],
                  "close": res["daily"]["close"], "ma5": res["daily"]["ma5"],
                  "below_ma5_now": res["daily"]["below_ma5_now"],
                  "kline": df_to_chart(trim(res["daily"]["daily_tail"]), ma5=True),
                  "div_count": res["daily_div"]},
        "m5": {"macd_chain": res["m5"]["macd_chain"], "kdj_chain": res["m5"]["kdj_chain"],
               "kline": df_to_chart(trim(res["m5"]["df"]), ma20=True),
               "macd_marks": mark_pairs(res["m5"]["pairs"]["macd_pairs"], res["m5"]["df"], m5o),
               "kdj_marks": mark_pairs(res["m5"]["pairs"]["kdj_pairs"], res["m5"]["df"], m5o)},
        "m15": {"gc_kdj": res["m15"]["gc_kdj"], "gc_macd": res["m15"]["gc_macd"],
                "macd_chain": res["m15"]["macd_chain"], "kdj_chain": res["m15"]["kdj_chain"],
                "kline": df_to_chart(trim(res["m15"]["df"])),
                "macd_marks": mark_pairs(res["m15"]["pairs"]["macd_pairs"], res["m15"]["df"], m15o),
                "kdj_marks": mark_pairs(res["m15"]["pairs"]["kdj_pairs"], res["m15"]["df"], m15o)},
        "m1": {"macd_chain": res["m1"]["macd_chain"],
               "kline": df_to_chart(trim(res["m1"]["df"])),
               "macd_marks": mark_pairs(res["m1"]["pairs"]["macd_pairs"], res["m1"]["df"], m1o)},
        "m30": {"gc_kdj": res["m30"]["gc_kdj"], "gc_macd": res["m30"]["gc_macd"],
                "macd_chain": res["m30"]["macd_chain"], "kdj_chain": res["m30"]["kdj_chain"],
                "kline": df_to_chart(trim(res["m30"]["df"])),
                "macd_marks": mark_pairs(res["m30"]["pairs"]["macd_pairs"], res["m30"]["df"], m30o)},
        "ma20_5m": res["ma20_5m"], "volume": res["volume"],
        "items": res["items"],
        "t_signals": res.get("t_signals", {}),
    }

    # 附指标序列（前端副图）
    def ind_series(df, cols):
        out = {}
        for c in cols:
            out[c] = [round(float(x), 3) for x in df[c].tail(
                {"dif": 260, "dea": 260, "bar": 260}.get(c, 240))]
        return out
    data["m5"]["inds"] = ind_series(res["m5"]["df"], ["dif", "dea", "bar", "kdj_k", "kdj_d", "kdj_j"])
    data["m15"]["inds"] = ind_series(res["m15"]["df"], ["dif", "dea", "bar", "kdj_k", "kdj_d", "kdj_j"])
    data["m1"]["inds"] = ind_series(res["m1"]["df"], ["dif", "dea", "bar"])
    data["m30"]["inds"] = ind_series(res["m30"]["df"], ["dif", "dea", "bar", "kdj_k", "kdj_d", "kdj_j"])
    data["daily"]["inds"] = ind_series(res["daily"]["daily_tail"], ["dif", "dea", "bar", "ma5"])
    return data
