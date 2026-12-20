# -*- coding: utf-8 -*-
"""批量实时报价 —— 一次请求拿到最多 400 只票的当日快照。

【为什么需要它】
两级漏斗的第一级要「用最便宜的方式判断这只票够不够资格做T」。资格判定只要
四样东西：日线历史（算 MA5/MA20/MA60/20日低/60日低/20日均价）、今日现价、
今日成交额、涨跌停价。除了日线历史，其余全部可以一只请求批量取回。

实测（2026-11-09）：`qt.gtimg.cn/q=` 单请求带 400 只，0.37 秒返回 200KB，
字段完整率 100%，包含：
    3 现价 / 4 昨收 / 5 今开 / 33 最高 / 34 最低
    36 成交量(手) / 37 成交额(万) / 47 涨停价 / 48 跌停价
由 36 与 37 可自算当日均价 VWAP = 额(万)×100 ÷ 量(手)（600519 实测 1442.85）。

注意：**批量报价只能替代「实时快照」，替代不了 K 线**。背离、金叉必须用
历史序列，那部分仍然只能逐票逐周期拉。所以这一层省掉的是「入口筛查的
全量 K 线」，不是「信号计算」。

【容错口径】
停牌（价 0）、字段不足 40、返回错误页、整块超时 —— 一律**跳过该票、不抛异常**，
由调用方决定降级（调用方拿到的是「没有这只票的报价」，不是「价格 0」）。
"""
from __future__ import annotations

import os
import threading
import time
import urllib.request

from . import netguard

try:                                   # 复用 data_fetch 的代码→符号映射，避免两套规则漂移
    from .data_fetch import tx_symbol as _tx_symbol, is_index as _is_index
except Exception:                      # 极端情况下（依赖缺失）退回本地映射
    def _is_index(code: str) -> bool:
        return code in ("999999", "000300", "399001", "399006", "000688")

    def _tx_symbol(code: str, is_idx: bool) -> str:
        if is_idx:
            return {"999999": "sh000001", "000300": "sh000300", "399001": "sz399001",
                    "399006": "sz399006", "000688": "sh000688"}.get(code, "sh" + code)
        if code[:2] in ("60", "68") or code[0] in ("5", "9"):
            return "sh" + code
        if code[:2] in ("00", "30", "12", "15", "16", "18", "39"):
            return "sz" + code
        if code[0] in ("4", "8"):
            return "bj" + code
        return "sh" + code

QUOTE_URL = "https://qt.gtimg.cn/q="
MAX_PER_CALL = 400          # 实测 400 只仍稳定；再多单 URL 过长，没必要冒险
TTL = float(os.environ.get("JT_QUOTE_TTL", "8"))
TIMEOUT = 10

UA = {"User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36"),
      "Referer": "https://gu.qq.com/"}

_cache = {}                 # code -> (ts, snap)
_lock = threading.Lock()
_flight = threading.Lock()  # 单飞：同一时刻只允许一块批量请求在路上
_stats = {"calls": 0, "codes": 0, "miss": 0, "fail": 0}


def symbol(code: str) -> str:
    """代码 → 腾讯行情写法。北交所 92 开头要 bj（data_fetch 里把它归到了 sh）。"""
    if not _is_index(code) and code.startswith("92"):
        return "bj" + code
    return _tx_symbol(code, _is_index(code))


def parse_text(text: str) -> dict:
    """解析 `v_sh600519="1~贵州茅台~600519~1444.99~...";` 形式的返回。

    纯函数，便于零网络测试。无效/停牌/字段不足一律丢弃。
    """
    out = {}
    for seg in text.split(";"):
        if "=" not in seg or "~" not in seg:
            continue
        try:
            body = seg.split('="', 1)[1].rstrip('"').strip()
        except IndexError:
            continue
        f = body.split("~")
        if len(f) < 40:
            continue
        code = (f[2] or "").strip()
        if not code.isdigit() or len(code) != 6:
            continue
        try:
            price = float(f[3])
            prev = float(f[4])
        except (TypeError, ValueError):
            continue
        if price <= 0 or prev <= 0:        # 停牌 / 未开盘
            continue

        def _f(i, d=0.0):
            try:
                return float(f[i])
            except (TypeError, ValueError, IndexError):
                return d

        vol = _f(36)
        amt = _f(37)
        snap = {
            "code": code,
            "name": (f[1] or "").strip(),
            "price": price,
            "prev_close": prev,
            "open": _f(5),
            "high": _f(33),
            "low": _f(34),
            "volume": vol,                 # 手
            "amount": amt,                 # 万元
            "vwap": round(amt * 100.0 / vol, 3) if vol > 0 and amt > 0 else price,
            "limit_up": _f(47),
            "limit_down": _f(48),
            "quote_time": (f[30] or "").strip(),
        }
        out[code] = snap
    return out


def _request(codes) -> dict:
    url = QUOTE_URL + ",".join(symbol(c) for c in codes)
    host = netguard.host_of(url)
    netguard.acquire(host=host)
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            text = r.read().decode("gbk", "ignore")
        netguard.report_ok(host)
        return parse_text(text)
    except Exception as e:                     # noqa: BLE001
        if netguard.is_network_error(e):
            netguard.report_fail(host)
        _stats["fail"] += 1
        return {}


def fetch(codes, ttl: float = None) -> dict:
    """返回 {code: snapshot}。只含拿到有效报价的代码；异常不抛。"""
    ttl = TTL if ttl is None else ttl
    codes = [str(c).strip() for c in (codes or []) if str(c).strip()]
    if not codes:
        return {}

    now = time.time()
    got, need = {}, []
    with _lock:
        for c in codes:
            hit = _cache.get(c)
            if hit and (now - hit[0]) < ttl:
                got[c] = hit[1]
            else:
                need.append(c)
    if not need:
        return got

    with _flight:                       # 单飞：并发调用的后来者排队，避免重复打同一批
        now = time.time()
        fresh = []
        with _lock:
            for c in need:              # 拿到锁后二次检查，别人可能刚拉完
                hit = _cache.get(c)
                if hit and (now - hit[0]) < ttl:
                    got[c] = hit[1]
                else:
                    fresh.append(c)
        for i in range(0, len(fresh), MAX_PER_CALL):
            chunk = fresh[i:i + MAX_PER_CALL]
            _stats["calls"] += 1
            try:
                part = _request(chunk)
            except Exception:          # noqa: BLE001  护栏：单块炸了不能拖垮整轮
                _stats["fail"] += 1
                part = {}
            _stats["codes"] += len(part)
            _stats["miss"] += len(chunk) - len(part)
            stamp = time.time()
            with _lock:
                for c, s in part.items():
                    _cache[c] = (stamp, s)
            got.update(part)
    return got


def get(code: str, ttl: float = None):
    """单只取报价；取不到返回 None。"""
    return fetch([code], ttl=ttl).get(str(code).strip())


def stats() -> dict:
    with _lock:
        return dict(_stats, cached=len(_cache), ttl=TTL)


def clear() -> None:
    with _lock:
        _cache.clear()
        for k in _stats:
            _stats[k] = 0
