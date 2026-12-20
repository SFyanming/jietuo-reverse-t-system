# -*- coding: utf-8 -*-
"""P1 回测：反T减仓点的「位」质量 —— 主跌波段黄金分割反抽位 vs 基线位（2026-11-16）

问题：个股从显著高点主跌后展开反抽，减仓点选在哪个「位」最好？
对照位（同一批下跌波段、同一套前瞻口径）：
    +3%        反抽低点上方 3%（旧收紧口径，已撤回方案的同源逻辑）
    MA20       反抽首次站上 20 日均线
    0.382/0.5/0.618   主跌波段黄金分割回撤位（知远口径）

每档位统计（减仓价按档位价成交的近似）：
    触发率    —— 多少比例的下跌波段反抽能摸到该位（砍机会率）
    接回率    —— 减仓后 10 个交易日内回落 ≥3% 的比例（反T第二腿能否接回）
    卖飞率    —— 减仓后 10 个交易日内再涨 ≥5% 的比例（减在半山腰卖飞）
    5日价差   —— 减仓价 → 第 5 日收盘的相对收益均值（先减后买回的毛价差）
    10日最大回落 —— 减仓后 10 日内最低点相对减仓价的平均深度

数据：腾讯日线前复权（与线上系统同源同口径），样本为中证全 market 流通市值
25~300 亿、非 ST、沪深主板的随机抽样。仅教学推演，不构成投资建议。
"""
import json
import os
import random
import sys
import time
import urllib.request

import numpy as np
import pandas as pd

import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

N_TARGET = 420
SEED = 20261116
MIN_DROP = 0.15          # 主跌波段最小跌幅
REBOUND_MAX = 60         # 反抽观察窗口（交易日）
FWD = 10                 # 前瞻窗口
BUYBACK = 0.03           # 接回判定：回落 3%
FLY = 0.05               # 卖飞判定：再涨 5%
ZONES = [("反抽+3%", "base3"), ("MA20", "ma20"),
         ("0.382位", 0.382), ("0.5位", 0.5), ("0.618位", 0.618)]

# ---------- 自带取数层：腾讯三域名轮换 + 按域名熔断 + 磁盘缓存（/tmp 清理前可续跑） ----------
TX_HOSTS = ["proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get",
            "ifzq.gtimg.cn/appstock/app/fqkline/get",
            "web.ifzq.gtimg.cn/appstock/app/fqkline/get"]
_broken = {}             # host -> 熔断截止时间戳
BREAK_SEC = 600
CACHE_DIR = "/tmp/golden_kline_cache"


def tx_symbol(code):
    return ("sh" if code.startswith("6") else "sz") + code


def fetch_daily_tx(code):
    """日线前复权 320 根；域名轮换 + 按域名熔断 + 磁盘缓存。"""
    os.makedirs(CACHE_DIR, exist_ok=True)
    fp = os.path.join(CACHE_DIR, code + ".json")
    if os.path.exists(fp):
        return pd.read_json(fp)
    sym = tx_symbol(code)
    last_err = None
    now = time.time()
    for host in TX_HOSTS:
        if _broken.get(host, 0) > now:
            continue
        url = f"https://{host}?param={sym},day,,,320,qfq"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                d = json.loads(r.read().decode("utf-8"))
            node = (d.get("data") or {}).get(sym) or {}
            rows = node.get("qfqday") or node.get("day") or []
            if not rows:
                raise RuntimeError("no rows")
            df = pd.DataFrame([{"time": pd.to_datetime(r[0]),
                                "open": float(r[1]), "close": float(r[2]),
                                "high": float(r[3]), "low": float(r[4]),
                                "volume": float(r[5] or 0)} for r in rows])
            df.to_json(fp)
            return df
        except Exception as e:                                   # noqa: BLE001
            last_err = e
            _broken[host] = now + BREAK_SEC                      # 按域名熔断，不拖累其他域名
    raise last_err or RuntimeError("all hosts broken")


def log(msg):
    print(msg, flush=True)


def fetch_universe(n_target):
    """腾讯行情排行（按成交量降序分页，本机东财全被掐）：活跃股即做T场景的真实池。
    过滤：沪深主板、非ST、流通市值 25~300 亿，随机抽样。"""
    out = []
    for page in range(8):
        off = page * 200
        url = ("https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
               "?board_code=aStock&sort_type=volume&direct=down&offset=%d&count=200" % off)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0",
                                                   "Referer": "https://gu.qq.com/"})
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.loads(r.read().decode("utf-8"))
        rows = (d.get("data") or {}).get("rank_list") or []
        if not rows:
            break
        for it in rows:
            code = (it.get("code") or "")
            name, ltsz = it.get("name") or "", it.get("ltsz")
            sym = code[2:] if code[:2] in ("sh", "sz") else ""
            if not (sym.startswith("60") or sym.startswith("00")):
                continue
            if "ST" in name.upper() or "退" in name:
                continue
            try:
                mv = float(ltsz) * 1e8
            except Exception:
                continue
            if 25e8 <= mv <= 300e8:
                out.append((sym, name))
        time.sleep(0.2)
    uniq = list(dict.fromkeys(out))
    random.seed(SEED)
    random.shuffle(uniq)
    log("universe 候选 %d，抽样 %d" % (len(uniq), min(n_target, len(uniq))))
    return uniq[:n_target]


def find_waves(hi, lo, n):
    """识别显著主跌波段：峰(前120日内最高) → 谷(20日窗口最低)，跌幅≥15%。
    谷之间至少间隔 15 天，避免同一段下跌重复计数。"""
    waves = []
    last_trough = -10**9
    for i in range(20, n - 2):
        w0, w1 = i - 10, min(i + 10, n - 1)
        if lo[i] > lo[w0:w1 + 1].min() + 1e-9:
            continue
        if i - last_trough < 15:
            continue
        j0 = max(0, i - 120)
        if i - 5 < j0 + 3:
            continue
        seg = hi[j0:i - 4]                      # 峰至少比谷早 5 天
        if len(seg) == 0:
            continue
        pk = float(seg.max())
        pj = j0 + int(seg.argmax())
        if pk <= 0 or (pk - lo[i]) / pk < MIN_DROP:
            continue
        waves.append((pj, i, pk, float(lo[i])))
        last_trough = i
    return waves


def zone_triggers(wave, hi, lo, cl, ma20, n):
    """反抽窗口内，各档位首次触及日。返回 {zone_key: (t_hit, fill_price)}"""
    pk_i, tr_i, pk, tr = wave
    rows = []
    for k in range(1, REBOUND_MAX + 1):
        t = tr_i + k
        if t >= n:
            break
        if lo[t] < tr - 1e-9:                   # 反抽途中跌破前低 → 波段失效
            break
        rows.append(t)
    res = {}
    # +3% 基线
    R = tr * 1.03
    for t in rows:
        if hi[t] >= R:
            res["base3"] = (t, R)
            break
    # MA20 基线
    for t in rows:
        m = ma20[t]
        if np.isfinite(m) and hi[t] >= m and tr_i + 3 <= t:   # 至少反抽3天后才算站上
            res["ma20"] = (t, max(m, tr * 1.001))             # 以档位价成交近似
            break
    # 黄金分割位（按 zone_key 存，与基线一致）
    for _label, zk in ZONES:
        if not isinstance(zk, float):
            continue
        R = tr + (pk - tr) * zk
        for t in rows:
            if hi[t] >= R:
                res[zk] = (t, R)
                break
    return res


def forward_stats(t_hit, fill, hi, lo, cl, n):
    e = min(t_hit + FWD, n - 1)
    if e <= t_hit:
        return None
    fut_lo = float(np.min(lo[t_hit:e + 1]))
    fut_hi = float(np.max(hi[t_hit:e + 1]))
    c5 = float(cl[min(t_hit + 5, n - 1)])
    return {
        "buyback": fut_lo <= fill * (1 - BUYBACK),
        "fly": fut_hi >= fill * (1 + FLY),
        "gap5": fill / c5 - 1.0,
        "maxdrop": fut_lo / fill - 1.0,
    }


def main():
    uni = fetch_universe(N_TARGET)
    agg = {k: [] for _, k in ZONES}
    n_wave = 0
    n_stock_ok = 0
    fails = []
    for idx, (code, name) in enumerate(uni):
        try:
            df = fetch_daily_tx(code)
        except Exception as e:                                   # noqa: BLE001
            fails.append(code)
            continue
        if df is None or len(df) < 80:
            continue
        n_stock_ok += 1
        hi, lo, cl = df["high"].values, df["low"].values, df["close"].values
        ma20 = pd.Series(cl).rolling(20).mean().values
        n = len(df)
        for wave in find_waves(hi, lo, n):
            n_wave += 1
            trig = zone_triggers(wave, hi, lo, cl, ma20, n)
            for _label, zk in ZONES:
                if zk not in trig:
                    continue
                t_hit, fill = trig[zk]
                st = forward_stats(t_hit, fill, hi, lo, cl, n)
                if st:
                    agg[zk].append(st)
        if (idx + 1) % 40 == 0:
            log("  … %d/%d 只完成，波段 %d" % (idx + 1, len(uni), n_wave))
        time.sleep(0.12)

    log("")
    log("样本：股票 %d 只（失败 %d）· 下跌波段 %d 段" % (n_stock_ok, len(fails), n_wave))
    hdr = "%-10s %6s %8s %9s %9s %10s %11s" % (
        "档位", "触发数", "触发率", "接回率", "卖飞率", "5日价差", "10日最大回落")
    log(hdr)
    log("-" * len(hdr) + "（触发率分母=波段数 %d）" % n_wave)
    rows = []
    for label, zk in ZONES:
        st = agg[zk]
        if not st:
            log("%-10s 无触发" % label)
            continue
        bb = np.mean([s["buyback"] for s in st])
        fy = np.mean([s["fly"] for s in st])
        g5 = np.mean([s["gap5"] for s in st])
        md = np.mean([s["maxdrop"] for s in st])
        rows.append((label, len(st), len(st) / n_wave, bb, fy, g5, md))
        log("%-10s %6d %7.1f%% %8.1f%% %8.1f%% %9.2f%% %10.2f%%" % (
            label, len(st), 100 * len(st) / n_wave, 100 * bb, 100 * fy,
            100 * g5, 100 * md))
    log("")
    log("口径：接回=减仓后10日内回落≥3%；卖飞=10日内再涨≥5%；")
    log("      5日价差=减仓价/第5日收盘-1（正=先减后买回赚毛价差）；成交按档位价近似。")
    json.dump({str(k): [{"buyback": bool(s["buyback"]), "fly": bool(s["fly"]),
                         "gap5": float(s["gap5"]), "maxdrop": float(s["maxdrop"])} for s in v]
               for k, v in agg.items()},
              open("/tmp/golden_bt_result.json", "w"), ensure_ascii=False)
    log("明细已存 /tmp/golden_bt_result.json")


if __name__ == "__main__":
    main()
