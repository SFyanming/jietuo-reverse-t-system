# -*- coding: utf-8 -*-
"""行情数据获取 —— 东财为主、腾讯为备的「双源多活」引擎

数据全部来自交易所公开行情，无任何虚构数据。

【为什么要双源】
实测（2026-10-16）：东方财富行情接口 push2his / push2 对本机所在的云机房 IP
（腾讯云上海）做了定向风控 —— TLS 握手能完成，但服务器直接关闭连接不回响应
（curl 报 `Empty reply from server`）；同一时刻、同一个解析 IP，在普通宽带上
访问完全正常（HTTP 200 且数据正确）。这会导致学员端「每天自动盯盘」整池扫描失败。

为保证系统不因单一数据源的机房策略而中断，本模块改为双源自动降级：

    主源：东方财富（akshare）
    备源：腾讯行情（原生 HTTP，与腾讯自选股同源）

【两源口径已实测逐条一致】（2026-10-16 对 603421 鼎信通讯）
    · 日线（前复权）OHLC：8/8 条完全相同，成交量同为 114533（单位：手）
    · 5 分钟线（不复权）OHLC：100/100 个时间点完全相同
    · 指数（上证 999999→sh000001）日线/分钟线均可获取
  => 无论走哪个源，指标与评分结果完全一致，不存在口径漂移。

【降级与冷却】
  东财任意一次请求失败即进入冷却期（默认 600 秒），冷却期内后续标的直接走腾讯，
  避免批量扫描时每只标的都先白等一次超时。
"""
import json
import os
import datetime
import http.cookiejar
import threading
import time
import socket
import urllib.error
import urllib.request

import pandas as pd

try:
    import akshare as ak
except Exception:  # 允许在未装 akshare 的环境下仅靠腾讯源运行
    ak = None

INDEX_CODES = {"999999": "上证指数", "000300": "沪深300", "399001": "深证成指",
               "399006": "创业板指", "000688": "科创50"}
# akshare 指数接口入参映射（上证指数在指数接口中为 000001）
INDEX_AK = {"999999": "000001", "000300": "000300", "399001": "399001",
            "399006": "399006", "000688": "000688"}
# 腾讯行情指数代码
TX_INDEX = {"999999": "sh000001", "000300": "sh000300", "399001": "sz399001",
            "399006": "sz399006", "000688": "sh000688"}

UA = {"User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36")}

COOLDOWN = 600.0          # 东财失败后的冷却秒数
_em_fail_at = 0.0          # 最近一次东财失败时间戳
_last_source = "东财"      # 最近一次成功取数所用的源（供前端溯源展示）

# ---------------- 扶摇（同花顺）日线主源 ----------------
# 2026-12-02 接入。扶摇官方前复权 adjust=forward 与腾讯 qfq 逐值对拍
# 100% 一致（4 只票 236 根：OHLC 价差 0.000；成交量恒 100 倍=股 vs 手），
# 故日线改走扶摇主源。它把腾讯每票的日线那一路请求彻底省掉，腾讯只剩 m1。
# Key 从服务器本地文件读（不进代码），缺失即自动退回腾讯，fail-safe。
_FUYAO_KEY_FILE = os.environ.get("FUYAO_KEY_FILE", "/home/ubuntu/jietuo/.fuyao_key")
_FUYAO_API = "https://fuyao.aicubes.cn/api/a-share/prices/historical"
_FUYAO_COOLDOWN = 300.0    # 扶摇限流/失败后冷却 5 分钟
_fy_fail_at = 0.0
_FY_MIN_GAP = 0.35         # 扶摇动态限流：单请求最小间隔，避免触发全局 429
_fy_last_req = 0.0


def _fy_key() -> str:
    """读本地 Key 文件（chmod 600），失败返回空串→自动退回腾讯。"""
    try:
        with open(_FUYAO_KEY_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except Exception:       # noqa: BLE001
        return ""


def _fy_ok() -> bool:
    return bool(_fy_key()) and (time.time() - _fy_fail_at) > _FUYAO_COOLDOWN


def _fy_fail():
    global _fy_fail_at
    _fy_fail_at = time.time()


def _fy_daily(code: str, is_idx: bool) -> pd.DataFrame:
    """扶摇前复权日线 → 统一列 time/open/high/low/close/volume（volume 股→手）。"""
    global _fy_last_req
    if is_idx:              # 指数扶摇口径未对拍，禁用，强制走腾讯
        raise RuntimeError("扶摇不供指数日线")
    key = _fy_key()
    if not key:
        raise RuntimeError("扶摇 Key 未配置")
    wait = _FY_MIN_GAP - (time.time() - _fy_last_req)
    if wait > 0:
        time.sleep(wait)
    _fy_last_req = time.time()
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - 400 * 86400 * 1000       # 400 天足够覆盖 120 根日线
    sym = code + (".SH" if code[:2] in ("60", "68", "9") else ".SZ")
    url = (f"{_FUYAO_API}?thscode={sym}&interval=1d&"
           f"start={start_ms}&end={end_ms}&adjust=forward")
    req = urllib.request.Request(url, headers={"X-api-key": key, **UA})
    body = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore")
    d = json.loads(body)
    if d.get("code") != 0 or not d.get("data"):
        raise RuntimeError(f"扶摇返回异常：{d.get('code')} {d.get('message', '')}")
    tz8 = datetime.timezone(datetime.timedelta(hours=8))
    rows = []
    for it in d["data"].get("item", []):
        t = datetime.datetime.fromtimestamp(it["date_ms"] / 1000, tz8).replace(tzinfo=None)
        rows.append((t, it["open_price"], it["high_price"], it["low_price"],
                     it["close_price"], it["volume"] / 100.0))  # 股→手，对齐腾讯口径
    if not rows:
        raise RuntimeError("扶摇日线为空")
    return pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "volume"])

# ---------------------------------------------------------------
# 统一数据窗口（关键！—— 评分可复现的前提）
#
# 实测发现：背离检测对「序列长度」敏感。同一只股票、同一份行情：
#   5 分钟 320 根 → KDJ 背离链 = 2（判 A 级）；截到 240 根 → 背离链 = 1（判 B 级）
# 原因是摆动低点在**整段序列**上识别、低点合并又是链式的，最后才按
# lookback 过滤；序列起点一变，「被合并掉的是哪个低点」就变，进而
# 影响背离配对与评分。
#
# 而两个数据源的返回长度不同：东财 5 分钟约 1500+ 根、腾讯固定 320 根。
# 若不裁剪，同一只股票换一个源就会得到不同评分（实测 002104 曾出现
# 60 分 / 55 分的漂移），学员端「同样的票、不同的分数」不可接受。
#
# 因此这里对**所有周期、所有数据源**统一裁剪到固定长度，长度直接取引擎
# 各周期的分析窗口（与 signal_engine 的 lookback 对齐），语义唯一：
#   「喂给引擎的数据 = 该周期的分析窗口」
# 两源均可在这些长度上稳定供数：腾讯各周期 320 根；
# 东财 5 分钟 1500+ / 15 分钟 500+ / 30 分钟 250+ / 1 分钟当日 240 根。
# ---------------------------------------------------------------
WINDOW = {"1": 240, "5": 290, "15": 180, "30": 150, "daily": 120}


def _clip(df: pd.DataFrame, n: int) -> pd.DataFrame:
    """统一裁剪到固定窗口，保证跨数据源结果可复现"""
    return df.tail(n).reset_index(drop=True)


# ---------------- 代码规范化 ----------------
def is_index(code: str) -> bool:
    return code in INDEX_CODES


def normalize_code(raw: str):
    """返回 (code, is_index)。支持 sh600519 / 600519 / 999999 等写法"""
    s = str(raw or "").strip().lower().replace(" ", "")
    for p in ("sh", "sz", "bj"):
        if s.startswith(p):
            s = s[2:]
            break
    if not (s.isdigit() and len(s) == 6):
        return None, False
    if s in INDEX_CODES:
        return s, True
    return s, False


def tx_symbol(code: str, is_idx: bool) -> str:
    """转成腾讯行情的标的写法（sh/sz/bj + 6位）"""
    if is_idx:
        return TX_INDEX.get(code, "sh" + code)
    if code[:2] in ("60", "68") or code[0] in ("5", "9"):
        return "sh" + code
    if code[:2] in ("00", "30", "12", "15", "16", "18", "39"):
        return "sz" + code
    if code[0] in ("4", "8"):
        return "bj" + code
    return "sh" + code


# ---------------- 源状态 ----------------
def data_source() -> str:
    return _last_source


def _em_ok() -> bool:
    return ak is not None and (time.time() - _em_fail_at) > COOLDOWN


def _em_fail():
    global _em_fail_at
    _em_fail_at = time.time()


def health() -> dict:
    return {"akshare": ak is not None,
            "em_ok": _em_ok(),
            "em_cooldown_left": max(0, int(COOLDOWN - (time.time() - _em_fail_at))),
            "fuyao_ok": _fy_ok(),
            "fuyao_key_set": bool(_fy_key()),
            "fuyao_cooldown_left": max(0, int(_FUYAO_COOLDOWN - (time.time() - _fy_fail_at))),
            "xueqiu_ok": _xq_ok(),
            "xueqiu_cooldown_left": max(0, int(_XQ_COOLDOWN - (time.time() - _xq_fail_at))),
            "last_source": _last_source}


# ---------------- 腾讯源（原生 HTTP） ----------------
# 2026-11-27 事故修复：WAF 会把 web.ifzq 的 mkline 301 甩到 web3.ifzq.gtimg.cn
# （该域名无公网 DNS 记录），urllib 默认跟随重定向 → 解析 web3 → Name or service
# not known，且 301 后还要把 ifzq/web 各自重试 2 次，白白烧掉节奏窗口。
# 正解：禁止跟随重定向——301/302 立即视为「该域名本次不可用」，交给三域名轮换
# 换下一个域名，绝不追进 WAF 的死胡同。
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_TX_OPENER = urllib.request.build_opener(_NoRedirect)


def _tx_get(url: str, enc: str = "utf-8", retry: int = 2) -> str:
    last = None
    for i in range(retry + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with _TX_OPENER.open(req, timeout=12) as r:
                return r.read().decode(enc, "ignore")
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                # WAF 甩客：不重试、不跟随，直接抛错让 _tx_rows 换下一个域名
                raise RuntimeError(f"HTTP {e.code} 重定向（WAF甩客）")
            last = e
            if i < retry:
                time.sleep(0.4 * (i + 1))
        except Exception as e:      # noqa: BLE001
            last = e
            if i < retry:
                time.sleep(0.4 * (i + 1))
    raise RuntimeError(f"腾讯行情请求失败：{last}")


def _tx_rows(code: str, is_idx: bool, kind: str, n: int = 320):
    """kind: 'day' 或 'm1'/'m5'/'m15'/'m30'

    2026-11-16 起走三域名轮换（事故：ifzq 被打密后返回 HTTP 200 + 空数据
    {"code":11,"data":""} 的 WAF 软禁形态，全池「数据待更新」两个扫描窗口）。
    熔断按域名记（一个好域名不能被坏域名连坐），坏域名 15 分钟内不再先试。
    proxy.finance.qq.com 不带指数数据（sh999999 恒为空），指数请求对它只跳过、不熔断。
    数据校验从严：code!=0 / data 为空 / 行为空 都算这个域名这次失败，换下一个——
    绝不把 200 空响应当「没数据」静默吞掉。
    """
    sym = tx_symbol(code, is_idx)
    if kind == "day":
        fq = "" if is_idx else "qfq"
        path = f"/appstock/app/fqkline/get?param={sym},day,,,{n},{fq}"
    else:
        path = f"/appstock/app/kline/mkline?param={sym},{kind},,{n}"
    last = None
    order = [h for h in TX_KLINE_HOSTS if _host_ok(h)] or list(TX_KLINE_HOSTS)
    for h in order:
        _tx_pace()
        # 2026-11-27 事故修复：proxy.finance.qq.com 是 ifzq 的镜像，路径必须带
        # /ifzqgtimg 前缀——缺前缀 fqkline 恒 501、mkline 恒 404（此前 proxy
        # 从未真正通过：ifzq/web 健康时轮换提前命中，bug 被掩盖；一旦双软禁
        # 流量全压 proxy 就整池失败）。
        p = ("/ifzqgtimg" + path) if "proxy" in h else path
        try:
            d = json.loads(_tx_get(f"https://{h}{p}"))
        except Exception as e:                      # noqa: BLE001
            _host_mark(h)
            last = f"{h}: {e}"
            continue
        node = ((d.get("data") or {}).get(sym) or {}) if isinstance(d, dict) else {}
        rows = []
        if kind == "day":
            rows = node.get("qfqday") or node.get("day") or []
        else:
            rows = node.get(kind) or []
        if not isinstance(d, dict) or d.get("code") not in (0, None) or not d.get("data"):
            # 200 软禁形态：{"code":11,"data":"","msg":"No dispatch info found"}
            _host_mark(h)
            last = f"{h} 软禁(code={d.get('code') if isinstance(d, dict) else '?'})"
            continue
        if not rows:
            # 行为空：proxy 不带指数（或该域名确无此标的）——跳过换下一个；
            # 指数请求对 proxy 只跳过不熔断，个股空数据也当坏（WAF 变种）。
            if is_idx and "proxy" in h:
                last = f"{h} 不带指数"
                continue
            _host_mark(h)
            last = f"{h} 未返回 {sym} 的 {kind} 数据"
            continue
        _host_clear(h)
        return rows
    # 2026-11-27：腾讯三域名全灭时，按 60s 节流解除东财冷却——下一只票立即
    # 重探东财，避免东财复活后仍被一次旧失败压着 10 分钟不用（腾讯被 WAF
    # 拦时全池空窗）。60s 只重探一次，防止东财真死时每票白等 12s 超时。
    global _em_fail_at, _em_reprobe_at
    if time.time() >= _em_reprobe_at:
        _em_fail_at = 0.0
        _em_reprobe_at = time.time() + 60.0
    raise RuntimeError(f"腾讯行情请求失败：{last}（三域名均不可用）")


TX_KLINE_HOSTS = ("ifzq.gtimg.cn", "web.ifzq.gtimg.cn", "proxy.finance.qq.com")
_HOST_COOLDOWN = 900            # 域名坏一次 → 15 分钟内不再第一个试它
_host_bad = {}                  # host -> bad-until 时间戳
# 全局节流：腾讯 K 线请求最少间隔 0.8s（2026-11-27 从 0.35 上调）。事故复盘：88 只
# × 6 请求 ≈ 528 个请求在 3 分钟内连发，ifzq/web 软禁时全压 proxy，扫到一半就被升级
# 成 JS 挑战页（11:07 那轮 36 成功后全灭）。0.8s 把单轮时长拉到 ~7 分钟、瞬时压力减半。
_TX_MIN_GAP = 0.8
_tx_last_req = 0.0
_em_reprobe_at = 0.0            # 腾讯全灭时下次允许重探东财的时间戳（60s 节流）

# 2026-11-27 根治 DNS 抽风（第三道锁）：/etc/hosts 钉死 IPv4 后，getaddrinfo
# 默认 AF_UNSPEC 仍会为 AAAA 去问 DNS——腾讯云内网 DNS（183.60.83.19）间歇性
# 无响应时，AAAA 查询超时把整个解析拖成 Name or service not known，hosts 里
# 好好的 IPv4 也用不上（glibc 把 AAAA 的失败传播到整体）。行情接口全部有
# A 记录、无人需要 IPv6——本进程内强制按 IPv4 解析，DNS 抽风彻底出局。
_orig_getaddrinfo = socket.getaddrinfo


def _getaddrinfo_v4(host, port, family=0, type=0, proto=0, flags=0):
    return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)


socket.getaddrinfo = _getaddrinfo_v4


def _host_ok(h: str) -> bool:
    return time.time() >= _host_bad.get(h, 0)


def _host_mark(h: str) -> None:
    _host_bad[h] = time.time() + _HOST_COOLDOWN


def _host_clear(h: str) -> None:
    _host_bad.pop(h, None)


def _tx_pace() -> None:
    """相邻两次腾讯 K 线请求之间强制留出间隔（防突发限流）。"""
    global _tx_last_req
    wait = _TX_MIN_GAP - (time.time() - _tx_last_req)
    if wait > 0:
        time.sleep(wait)
    _tx_last_req = time.time()


def _tx_minute(code: str, is_idx: bool, period: str) -> pd.DataFrame:
    rows = _tx_rows(code, is_idx, "m" + period)
    recs = []
    for r in rows:
        recs.append({"time": pd.to_datetime(str(r[0]), format="%Y%m%d%H%M"),
                     "open": float(r[1]), "close": float(r[2]),
                     "high": float(r[3]), "low": float(r[4]),
                     "volume": float(r[5] or 0)})
    return pd.DataFrame(recs)


def _tx_daily(code: str, is_idx: bool) -> pd.DataFrame:
    rows = _tx_rows(code, is_idx, "day", n=320)
    recs = []
    for r in rows:
        recs.append({"time": pd.to_datetime(r[0]),
                     "open": float(r[1]), "close": float(r[2]),
                     "high": float(r[3]), "low": float(r[4]),
                     "volume": float(r[5] or 0)})
    return pd.DataFrame(recs)


# ---------------- 新浪源（第三备，腾讯云机房实测可用） ----------------
def _sina_get(url, enc="gbk", retry=2):
    last = None
    for i in range(retry + 1):
        try:
            req = urllib.request.Request(
                url, headers={**UA, "Referer": "https://finance.sina.com.cn"})
            with urllib.request.urlopen(req, timeout=12) as r:
                return r.read().decode(enc, "ignore")
        except Exception as e:
            last = e
            if i < retry:
                time.sleep(0.4 * (i + 1))
    raise RuntimeError("新浪行情请求失败：" + str(last))


def _sina_sym(code, is_idx):
    if is_idx:
        return TX_INDEX.get(code, "sh" + code)
    return tx_symbol(code, False)


def _sina_minute(code, is_idx, period):
    sym = _sina_sym(code, is_idx)
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "CN_MarketData.getKLineData?symbol=%s&scale=%s&ma=no&datalen=320"
           % (sym, period))
    rows = json.loads(_sina_get(url))
    if not rows:
        raise RuntimeError("新浪行情未返回 %s 的 %s 数据" % (sym, period))
    recs = []
    for r in rows:
        recs.append({
            "time": pd.to_datetime(r["day"], format="%Y-%m-%d %H:%M:%S"),
            "open": float(r["open"]), "close": float(r["close"]),
            "high": float(r["high"]), "low": float(r["low"]),
            # 新浪成交量单位为「股」，引擎统一用「手」，÷100 对齐腾讯/东财口径
            "volume": float(r["volume"]) / 100.0})
    return pd.DataFrame(recs)


def _sina_daily(code, is_idx):
    sym = _sina_sym(code, is_idx)
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "CN_MarketData.getKLineData?symbol=%s&scale=240&ma=no"
           "&datalen=320&qfq=1" % sym)
    rows = json.loads(_sina_get(url))
    if not rows:
        raise RuntimeError("新浪行情未返回 %s 的日线数据" % sym)
    recs = []
    for r in rows:
        recs.append({
            "time": pd.to_datetime(r["day"], format="%Y-%m-%d"),
            "open": float(r["open"]), "close": float(r["close"]),
            "high": float(r["high"]), "low": float(r["low"]),
            # 新浪成交量单位为「股」，引擎统一用「手」，÷100 对齐腾讯/东财口径
            "volume": float(r["volume"]) / 100.0})
    return pd.DataFrame(recs)


# ---------------- 东财源（akshare） ----------------
def _em_minute(code: str, is_idx: bool, period: str) -> pd.DataFrame:
    if is_idx:
        df = ak.index_zh_a_hist_min_em(symbol=INDEX_AK.get(code, code), period=period)
    else:
        df = ak.stock_zh_a_hist_min_em(symbol=code, period=period, adjust="")
    df = df.rename(columns={"时间": "time", "开盘": "open", "收盘": "close",
                            "最高": "high", "最低": "low", "成交量": "volume"})
    df["time"] = pd.to_datetime(df["time"])
    return df[["time", "open", "high", "low", "close", "volume"]].copy()


def _em_daily(code: str, is_idx: bool) -> pd.DataFrame:
    if is_idx:
        df = ak.index_zh_a_hist(symbol=INDEX_AK.get(code, code), period="daily")
    else:
        df = ak.stock_zh_a_hist(symbol=code, period="daily", adjust="qfq")
    df = df.rename(columns={"日期": "time", "开盘": "open", "收盘": "close",
                            "最高": "high", "最低": "low", "成交量": "volume"})
    df["time"] = pd.to_datetime(df["time"])
    return df[["time", "open", "high", "low", "close", "volume"]].copy()


# ---------------- 对外统一接口（双源自动降级） ----------------
# ---------------- 雪球 m1 备用源 ----------------
# 2026-12-02 接入。实测 period=1m 稳定 320 根；与腾讯 m1 逐值对拍
# 81 根 100% 一致（OHLC 价差 0），成交量恒 100 倍（股 vs 手）。
# 定位为「腾讯 m1 失败后的备源」：主源仍是腾讯，只有腾讯三域名全灭时才用雪球，
# 避免新增主源带来的账号频控风险。指数未对拍，禁用。
_XQ_API = "https://stock.xueqiu.com/v5/stock/chart/kline.json"
_XQ_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
_XQ_COOLDOWN = 300.0          # 雪球失败后冷却 5 分钟
_xq_fail_at = 0.0
_XQ_MIN_GAP = 0.6             # 雪球频控保守间隔
_xq_last_req = 0.0
_xq_cookie_at = 0.0           # cookie 会话建立时间（约 1 小时有效）
_xq_opener = None


def _xq_ok() -> bool:
    return (time.time() - _xq_fail_at) > _XQ_COOLDOWN


def _xq_session():
    """复用 cookie 会话（雪球接口必须带 www 首页种的 u/cookiesu cookie）。"""
    global _xq_opener, _xq_cookie_at
    if _xq_opener is not None and (time.time() - _xq_cookie_at) < 1800:
        return _xq_opener
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [("User-Agent", _XQ_UA)]
    op.open("https://www.xueqiu.com/", timeout=12).read()
    _xq_opener, _xq_cookie_at = op, time.time()
    return op


def _xq_minute(code: str, is_idx: bool, period: str) -> pd.DataFrame:
    """雪球 1 分钟线 → 统一列（volume 股→手）。仅个股 m1。"""
    global _xq_last_req, _xq_opener, _xq_cookie_at
    if is_idx or period != "1":
        raise RuntimeError("雪球仅对拍过个股 m1")
    # 雪球代码格式是「前缀+代码」（SZ300394），与扶摇的「代码.后缀」不同
    sym = ("SH" if code[:2] in ("60", "68", "9") else "SZ") + code
    for attempt in range(2):          # cookie 失效则重建一次
        op = _xq_session()
        wait = _XQ_MIN_GAP - (time.time() - _xq_last_req)
        if wait > 0:
            time.sleep(wait)
        _xq_last_req = time.time()
        now = int(time.time() * 1000)
        url = (f"{_XQ_API}?symbol={sym}&begin={now}&period=1m&"
               f"type=before&count=-320&indicator=kline")
        req = urllib.request.Request(url, headers={"User-Agent": _XQ_UA,
                                                   "Referer": "https://xueqiu.com/"})
        d = json.loads(op.open(req, timeout=15).read().decode("utf-8", "ignore"))
        data = d.get("data") or {}
        if data.get("item"):
            break
        if d.get("error_code") == 400016 and attempt == 0:  # cookie 失效
            _xq_opener = None
            continue
        raise RuntimeError(f"雪球 m1 空数据：{d.get('error_code')} {d.get('error_description', '')}")
    cols = data["column"]
    tz8 = datetime.timezone(datetime.timedelta(hours=8))
    rows = []
    for row in data["item"]:
        rec = dict(zip(cols, row))
        t = datetime.datetime.fromtimestamp(rec["timestamp"] / 1000, tz8).replace(tzinfo=None)
        rows.append((t, rec["open"], rec["high"], rec["low"],
                     rec["close"], rec["volume"] / 100.0))   # 股→手，对齐腾讯口径
    if not rows:
        raise RuntimeError("雪球 m1 为空")
    df = pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "volume"])
    return df.sort_values("time").reset_index(drop=True)


def fetch_minute(code: str, is_idx: bool, period: str) -> pd.DataFrame:
    """period: '1'/'5'/'15'/'30'，统一列名 time/open/high/low/close/volume。

    源顺序（2026-11-27 减量改造）：东财是死源（机房被风控，只做白等探测），
    真正供数的分周期：
      · 5/15/30 分钟：新浪(主)→腾讯(备)。腾讯对服务器 IP 反复进惩罚盒，
        2026-11-27 全池「数据待更新」的根因。分钟线不涉及复权（红线只禁
        新浪日线），把 3/4 的分钟请求挪到新浪，单轮腾讯请求量降约 2/3。
      · 1 分钟：腾讯(主)。新浪没有 scale=1（实测返回 null），m1 只有腾讯有。
    返回统一裁剪到最后 WINDOW 根，保证跨数据源结果可复现。"""
    global _last_source
    if _em_ok():
        try:
            df = _em_minute(code, is_idx, period)
            _last_source = "东财"
            return _clip(df, WINDOW[period])
        except Exception:           # noqa: BLE001
            _em_fail()
    if period != "1":
        try:
            df = _sina_minute(code, is_idx, period)
            _last_source = "新浪"
            return _clip(df, WINDOW[period])
        except Exception:           # noqa: BLE001
            pass
    try:
        df = _tx_minute(code, is_idx, period)
        _last_source = "腾讯"
        return _clip(df, WINDOW[period])
    except Exception:               # noqa: BLE001
        # 2026-12-02：腾讯 m1 全灭（WAF 封禁）时回退雪球。与腾讯 m1 已逐值对拍
        # 100% 一致，fail-closed 守卫拿到的仍是可信数据。指数未对拍，不走雪球。
        if period == "1" and not is_idx and _xq_ok():
            try:
                df = _xq_minute(code, is_idx, period)
                _last_source = "雪球"
                return _clip(df, WINDOW[period])
            except Exception:       # noqa: BLE001
                global _xq_fail_at
                _xq_fail_at = time.time()
        raise


def fetch_daily(code: str, is_idx: bool, days: int = None) -> pd.DataFrame:
    """日线（前复权），统一列名 time/open/high/low/close/volume。
    日线坚持腾讯前复权源：东财在腾讯云机房被定向风控（exit 52）不可用；
    新浪 qfq 参数在机房被 CDN 偶发忽略（静默返回后复权/不复权，会污染破五
    与背离评分），故日线不接新浪。分钟线/名称已接新浪做真冗余（见
    fetch_minute/fetch_name）。数据窗口同样是最后 WINDOW 根。"""
    global _last_source
    # 2026-12-02 起日线主源=扶摇（同花顺官方前复权，与腾讯 qfq 逐值 100% 对拍）。
    # 个案股走扶摇，指数走腾讯（指数口径未对拍，禁接）。扶摇失败/限流自动退回腾讯。
    if _fy_ok() and not is_idx:
        try:
            df = _fy_daily(code, is_idx)
            _last_source = "扶摇"
            return _clip(df, WINDOW["daily"])
        except Exception:           # noqa: BLE001
            _fy_fail()
    if _em_ok():
        try:
            df = _em_daily(code, is_idx)
            _last_source = "东财"
            return _clip(df, WINDOW["daily"])
        except Exception:           # noqa: BLE001
            _em_fail()
    df = _tx_daily(code, is_idx)
    _last_source = "腾讯"
    return _clip(df, WINDOW["daily"])


# ---------------- 日线历史长缓存（仅供 pool_gate 入口筛查使用） ----------------
# 两级漏斗（JT_TIER=1）的资格判定只需要「截至昨日的日线历史」，一天只新增一根，
# 长缓存（默认 6 小时）后筛查几乎零 K 线请求；今日那根由 quote_batch 报价覆盖拼上
# （pool_gate.build_daily）。绝不用于信号计算——信号仍走 fetch_daily 实时口径。
HIST_TTL = float(os.environ.get("JT_HIST_TTL", "21600"))

_hist_cache = {}          # code -> (ts, df)
_hist_locks = {}
_hist_lock = threading.Lock()
_hist_stats = {"hit": 0, "miss": 0}


def _hist_cached(code, loader):
    """TTL 缓存 + 单飞。返回副本，防止调用方就地改列污染缓存。"""
    now = time.time()
    hit = _hist_cache.get(code)
    if hit and (now - hit[0]) < HIST_TTL:
        _hist_stats["hit"] += 1
        return hit[1].copy()
    with _hist_lock:
        lk = _hist_locks.setdefault(code, threading.Lock())
    with lk:
        now = time.time()          # 拿到锁后二次检查：可能别人刚拉完
        hit = _hist_cache.get(code)
        if hit and (now - hit[0]) < HIST_TTL:
            _hist_stats["hit"] += 1
            return hit[1].copy()
        df = loader()
        if df is not None and len(df):
            _hist_cache[code] = (now, df.copy())
            _hist_stats["miss"] += 1
        return df


def fetch_daily_history(code: str, is_idx: bool) -> pd.DataFrame:
    """日线历史（长缓存）。仅供 pool_gate 入口筛查使用，不用于信号计算。"""
    return _hist_cached(code, lambda: fetch_daily(code, is_idx))


def fetch_name(code: str, is_idx: bool) -> str:
    global _last_source
    if is_idx:
        return INDEX_CODES.get(code, "指数")
    if _em_ok():
        try:
            info = ak.stock_individual_info_em(symbol=code)
            d = dict(zip(info["item"], info["value"]))
            name = str(d.get("股票简称", "") or "")
            if name:
                _last_source = "东财"
                return name
        except Exception:           # noqa: BLE001
            _em_fail()
    # 名称源顺序（2026-11-27）：东财(死源)→新浪→腾讯。新浪 hq 一次请求就有
    # 名称，比 qt.gtimg 稳（腾讯惩罚盒时 v_pv_none_match 也要白等一次）。
    try:
        sym = tx_symbol(code, False)
        txt = _sina_get(f"https://hq.sinajs.cn/list={sym}")
        arr = txt.split('="')[1].split(",")
        name = (arr[0] or "").strip()
        if name:
            _last_source = "新浪"
            return name
    except Exception:               # noqa: BLE001
        pass
    try:
        sym = tx_symbol(code, False)
        txt = _tx_get(f"https://qt.gtimg.cn/q={sym}", enc="gbk", retry=1)
        arr = txt.split('="')[1].split("~")
        name = (arr[1] or "").strip()
        if name:
            _last_source = "腾讯"
            return name
    except Exception:               # noqa: BLE001
        pass
    return code


# ---------------- 股票列表（搜索联想） ----------------
def stock_list(force: bool = False) -> list:
    """全量 A 股代码/名称。优先用本地缓存（stocklist.json），
    缓存缺失且东财可达时刷新；服务器上东财受限时直接用缓存。"""
    import os
    cache = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "stocklist.json")
    if not force and os.path.isfile(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                rows = json.load(f)
            if rows:
                return rows
        except Exception:           # noqa: BLE001
            pass
    if ak is not None and _em_ok():
        try:
            df = ak.stock_info_a_code_name()
            rows = [{"code": str(r["code"]), "name": str(r["name"])}
                    for _, r in df.iterrows()]
            rows.insert(0, {"code": "999999", "name": "上证指数"})
            try:
                with open(cache, "w", encoding="utf-8") as f:
                    json.dump(rows, f, ensure_ascii=False)
            except Exception:       # noqa: BLE001
                pass
            return rows
        except Exception:           # noqa: BLE001
            _em_fail()
    return []
