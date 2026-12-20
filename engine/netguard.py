# -*- coding: utf-8 -*-
"""出口护栏：令牌桶限速 + **按域名隔离**的熔断。

【为什么必须有】
腾讯行情对本机出口 IP（118.25.46.83）有风控：短时间请求偏密就返回 501，
而且同一份 K 线会被**日线、周线一起挂**——整池扫描全红。更糟的是现有代码
失败后不做任何降温，下一轮照样按原节奏打过去，等于持续往风控枪口上撞。

这里补两件事：
  ① 令牌桶：全进程所有出站行情请求共用一个桶（保护的是同一个出口 IP），
     超出速率就排队等。默认 12 次/秒（线上真实用量约 2~3 次/秒，等于零影响）。
  ② 熔断：按**域名**独立计数。连续 8 次网络级失败（连接错误 / HTTP 5xx）→
     该域名熔断 90 秒，期间请求立即失败、一个字节都不发；冷却后半开，
     只放 1 个试探请求，成功闭合，失败再开 90 秒。

【为什么熔断必须按域名隔离（实测教训）】
2026-11-09 实测：`ifzq.gtimg.cn` 返回 501 的同时，`web.ifzq.gtimg.cn` 与
`proxy.finance.qq.com` 都是 200、内容一致。第一版做成了全局熔断，结果
ifzq 被限流后把两个健康的备用域名一起挡死，日线整层失败——护栏自己变成了
故障源。所以熔断状态必须挂在域名上，一个域名被限流不影响另外两个。

【为什么只认网络级失败】
「请求成功但没返回这只票的数据」（新股/停牌/代码错）不是风控信号，
算进去会导致长期误熔断。只有连接异常与 HTTP 5xx 才计数。

【默认值为什么这么宽】
改造前线上只有个位数学员、峰值约 2~3 次/秒。默认 12 次/秒、桶容量 24，
正常负载下 acquire() 永远不等待——「装了护栏但不改变现状」。
要压得更低只需设环境变量 JT_RATE。
"""
from __future__ import annotations

import os
import threading
import time
from urllib.parse import urlparse

RATE = float(os.environ.get("JT_RATE", "12"))          # 每秒补充的令牌数（全 IP 共用）
BURST = float(os.environ.get("JT_BURST", "24"))        # 桶容量（允许的瞬时突发）
FAIL_THRESHOLD = int(os.environ.get("JT_BREAK_N", "8"))
COOLDOWN = float(os.environ.get("JT_BREAK_SEC", "90"))
ENABLED = os.environ.get("JT_GUARD", "1") != "0"

_clock = time.monotonic          # 便于测试注入
_sleep = time.sleep

_lock = threading.Lock()
_tokens = BURST
_last = _clock()
_breakers = {}                   # host -> {"streak": int, "open_until": float, "half": bool}
_stats = {"ok": 0, "fail": 0, "tripped": 0, "waited": 0, "rejected": 0}

DEFAULT_HOST = "default"


class CircuitOpen(RuntimeError):
    """熔断开启中——请求被本地直接拒绝，没有发出。"""


def host_of(url_or_host: str) -> str:
    """从 URL 里取域名；传入的已经是域名就原样返回。"""
    if not url_or_host:
        return DEFAULT_HOST
    if "://" in url_or_host:
        return urlparse(url_or_host).netloc or DEFAULT_HOST
    return url_or_host


def _refill(now: float) -> None:
    global _tokens, _last
    elapsed = now - _last
    if elapsed > 0:
        _tokens = min(BURST, _tokens + elapsed * RATE)
        _last = now


def _breaker(host: str) -> dict:
    b = _breakers.get(host)
    if b is None:
        b = {"streak": 0, "open_until": 0.0, "half": False}
        _breakers[host] = b
    return b


def acquire(cost: float = 1.0, timeout: float = 8.0, host: str = DEFAULT_HOST) -> None:
    """取一个令牌。必要时阻塞等待；该域名熔断中则立刻抛 CircuitOpen。"""
    global _tokens, _last
    if not ENABLED:
        return
    host = host_of(host)
    deadline = _clock() + timeout
    while True:
        with _lock:
            now = _clock()
            b = _breaker(host)
            if b["open_until"] and now < b["open_until"]:
                _stats["rejected"] += 1
                raise CircuitOpen("%s 熔断中，%.0f 秒后重试" % (host, b["open_until"] - now))
            if b["open_until"] and now >= b["open_until"]:
                # 冷却结束 → 半开：清空该域名令牌消耗，只放一个试探
                b["open_until"] = 0.0
                b["half"] = True
            _refill(now)
            if _tokens >= cost:
                _tokens -= cost
                return
            need = (cost - _tokens) / RATE if RATE > 0 else 0.05
            _stats["waited"] += 1
        if _clock() >= deadline:
            raise CircuitOpen("出口限速排队超时（%.1f 秒）" % timeout)
        _sleep(min(need, 0.2))


def report_ok(host: str = DEFAULT_HOST) -> None:
    """该域名一次成功：清它的失败计数、闭合它的熔断。"""
    with _lock:
        _stats["ok"] += 1
        b = _breaker(host_of(host))
        b["streak"] = 0
        b["open_until"] = 0.0
        b["half"] = False


def report_fail(host: str = DEFAULT_HOST) -> None:
    """该域名一次网络级失败：累加，达到阈值就单独熔断它。"""
    with _lock:
        _stats["fail"] += 1
        b = _breaker(host_of(host))
        b["streak"] += 1
        if b["streak"] >= FAIL_THRESHOLD:
            b["open_until"] = _clock() + COOLDOWN
            b["half"] = False
            _stats["tripped"] += 1


def is_open(host: str = DEFAULT_HOST) -> bool:
    with _lock:
        b = _breaker(host_of(host))
        return bool(b["open_until"] and _clock() < b["open_until"])


def is_network_error(exc: BaseException) -> bool:
    """只有「连接层失败 / HTTP 5xx」才算风控信号；数据为空不算。"""
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code >= 500
    txt = repr(exc)
    return any(k in txt for k in (
        "URLError", "timeout", "timed out", "Connection", "RemoteDisconnected",
        "Reset", "SSL", "EOF", "501", "502", "503", "504"))


def state() -> dict:
    with _lock:
        now = _clock()
        hosts = {}
        for h, b in _breakers.items():
            hosts[h] = {"open": bool(b["open_until"] and now < b["open_until"]),
                        "open_left": round(max(0.0, b["open_until"] - now), 1),
                        "fail_streak": b["streak"], "half_open": b["half"]}
        return {
            "enabled": ENABLED, "rate": RATE, "burst": BURST,
            "tokens": round(_tokens, 2),
            "fail_threshold": FAIL_THRESHOLD, "cooldown": COOLDOWN,
            "hosts": hosts, **_stats,
        }


def reset(host: str = None) -> None:
    """测试用：清空状态。给 host 只清该域名，否则全清。"""
    global _tokens, _last
    with _lock:
        if host is None:
            _breakers.clear()
            _tokens = BURST
            _last = _clock()
            for k in _stats:
                _stats[k] = 0
        else:
            _breakers.pop(host_of(host), None)


def _set_clock(fn, sleep_fn=None) -> None:
    """测试用：注入假时钟/假 sleep。"""
    global _clock, _sleep, _last
    _clock = fn
    if sleep_fn is not None:
        _sleep = sleep_fn
    _last = _clock()
