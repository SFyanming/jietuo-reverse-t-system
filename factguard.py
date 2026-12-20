# -*- coding: utf-8 -*-
"""factguard.py — 「文案里的数字必须是真数字」闸门（fail-closed）

事故现场（2026-11-11，兴森科技 002436）
--------------------------------------
现价 29.72，已连续 3 个交易日站在 MA5（27.51）上方、高出 8.03%，MA5 由 27.17
上翘到 27.51，当日还放量突破 MA10。卡片却写：
    「还在 5 日线之下」「下跌通道里的反弹」
学员照这句话会做反方向的动作 —— 这是致命误判，不是措辞问题。同一天还抓到第二只
（科翔股份 300903，差 4.5% 却被说成「在 MA5 附近来回」）。

为什么不是「再改那两行」，而是加一道闸门
----------------------------------------
趋势文案散落在 trend_of() / situation_guide() 的十几个分支里，每个分支都在手写
「在 MA5 下方」「高出 3%」「空头排列」这类断言。只要新加一个分支忘了同步、或者
某个 if 的判断条件被改动，同一起事故就换个票再演一遍。

所以这里不修文案，而是给所有要发给学员的文本加一道**独立复算**：

  1. 文本里每一条可验证断言，拿真实数据重算一遍
       · 「MA5（27.51）」括号里的值 → 必须真等于 MA5（防拿旧数据说话）
       · 「现价 29.72」            → 必须真等于当前价
       · 「在 MA5 下方 / 上方 / 附近」→ 必须与现价真实相对位置一致
       · 「上方 8.0%」「高出 4.5%」 → 必须与真实距离一致（±0.25 个点）
       · 「MA5 上翘 / 往下弯」      → 必须与 ma5_slope 方向一致
       · 「空头排列 / 依次向下」    → 必须 ma5<ma10<ma20
       · 同句既「站上 MA5」又「MA5 下方」→ 自相矛盾
  2. 趋势结论本身也要过：key=down 时，不允许是「站上 MA5 两成以上 + MA5 上翘
     + 已站上 MA10」——那正是 002436 的错法
  3. 有一条对不上 → 该字段整体降级，绝不把错话发出去
       · 趋势卡 → 换成只用真实数值拼的中性句（信息不丢，只是不再下结论）
       · 操作正文 → 违例的那几条剔除 + 追加一句「已隐藏，刷新后再看」
  4. 每次拦截写 safety.log（tag=FACT_VIOLATION），线上可直接数出来

条件句不参与审计：「反弹到 MA5 上方再减」「跌回 MA5 下方才算失败」是未来条件，
不是对当下的断言，硬判会误伤 —— 见 _COND_RE。

用法
----
    from factguard import guard_trend, guard_guide
    tr = guard_trend(trend_of(it), it)       # trend_of 的返回值
    g  = guard_guide(situation_guide(...))   # 出门前最后一道
"""
from __future__ import annotations

import os
import re
import time

_BASE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(_BASE, "safety.log")

TOL_VAL = 0.02          # 括号里的价格允许误差（两位小数四舍五入）
TOL_PCT = 0.30          # 百分比允许误差（一位小数 + 取整口径差）
NEAR_PCT = 2.0          # 说「附近」时允许的最大距离
SLOPE_EPS = 0.02        # 说「上翘 / 往下弯」时要求的方向最小幅度

_TAG = re.compile(r"</?[a-zA-Z][^>]*>")
_MA_ANY = re.compile(r"MA(5|10|20)")
# 「反弹到 MA5 上方」「跌回 MA5 下方」「等它反抽到…」——未来条件，不是当下断言
_COND_RE = re.compile(
    r"(?:反抽到|反弹到|涨到|冲到|回到|跌回|跌到|等到|等它|等|待|如果|一旦|若|"
    r"之后|以后|才能|才算|就算|再接|再减|再买|再卖|站回)\s*$")

_VI = {"n": 0, "by_rule": {}, "last": []}


# ---------------------------------------------------------------- 基础工具
def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def strip_tags(t):
    return _TAG.sub("", t or "")


def _merge(*srcs):
    """把多份价格字段合并成一张平表（先到先得，空值跳过）。"""
    out = {}
    for s in srcs:
        if not isinstance(s, dict):
            continue
        for k, v in s.items():
            if out.get(k) is not None:
                continue
            n = _num(v)
            if n is not None:
                out[k] = n
    return out


def _calc_ldn(prev_close, code):
    """跌停价独立回算（与 watch.summarize 同口径）：创业板 300/301、
    科创板 688/689 ±20%，其余主板/ETF ±10%（池内无 ST）。
    复核不信任「算好的字段」——旧 summary 没写 limit_dn_px 也能独立验真。"""
    try:
        pc = float(prev_close or 0)
    except (TypeError, ValueError):
        return None
    if pc <= 0:
        return None
    pct = 0.20 if str(code or "").startswith(("300", "301", "688", "689")) else 0.10
    return round(pc * (1 - pct), 2)


def _pxmap(*srcs):
    """统一取价：{price, '5', '10', '20', hi20, lo20, slope}"""
    m = _merge(*srcs)

    def g(*keys):
        for k in keys:
            if m.get(k) is not None:
                return m[k]
        return None

    return {
        "price": g("price"),
        "5": g("ma5"),
        # 日线 MA10：it 里叫 ma10；日线 MA20 在 it 里叫 ma20d，在 trend 的 px 里叫 ma20
        "10": g("ma10", "ma10d"),
        "20": g("ma20d", "ma20", "ma20_day"),
        "hi20": g("hi20"),
        "lo20": g("lo20"),
        "slope": g("ma5_slope", "slope"),
        # 主跌波段 0.5 反抽位（summarize 呈现层数据；没有就是 None → 文本不许写）
        "half": g("half_retrace"),
        # 跌停价：优先取 summarize 写好的字段，缺了就独立回算（旧数据/滚动升级期间也能验真）
        "ldn": g("limit_dn_px") or _calc_ldn(m.get("prev_close"), m.get("code")),
    }


def _f2(v):
    return "—" if v is None else "%.2f" % v


def _log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("%s\tFACT_VIOLATION\t%s\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def _record(bad):
    if not bad:
        return
    _VI["n"] += len(bad)
    for b in bad:
        _VI["by_rule"][b["rule"]] = _VI["by_rule"].get(b["rule"], 0) + 1
    _VI["last"] = (bad + _VI["last"])[:40]
    _log(" ; ".join("%s[%s] %s" % (b["rule"], b.get("where", ""), b["detail"])
                    for b in bad))


def stats():
    return {"n": _VI["n"], "by_rule": dict(_VI["by_rule"]),
            "last": list(_VI["last"])}


def reset():
    _VI["n"] = 0
    _VI["by_rule"] = {}
    _VI["last"] = []


# ---------------------------------------------------------------- 文本断言
def _nearest_line(t, pos):
    """取 pos 之前最近的一条均线编号（用来判断「高出 8%」是相对哪条线）。"""
    best = None
    for m in _MA_ANY.finditer(t, 0, pos):
        best = m.group(1)
    return best


def check_text(text, px, where=""):
    """审计一段面向学员的文本；返回违例列表（空 = 通过）。"""
    bad = []
    t = strip_tags(text)
    if not t.strip():
        return bad
    P = px if isinstance(px, dict) and "5" in px else _pxmap(px)
    price, ma5, ma10, ma20, slope = (P["price"], P["5"], P["10"], P["20"],
                                     P["slope"])

    def add(rule, detail):
        bad.append({"rule": rule, "where": where, "detail": detail})

    # ---- 1) 现价必须是真的现价（防拿上一次扫描的价说话）----
    if price is not None:
        for m in re.finditer(r"现价\s*(\d+(?:\.\d+)?)", t):
            claimed = float(m.group(1))
            if abs(claimed - price) > TOL_VAL:
                add("stale_price", "文字写现价 %s，实际 %s" % (claimed, price))

    # ---- 2) 括号（或空格）里的均线值必须真等于那条线 ----
    for m in re.finditer(
            r"MA(5|10|20)\s*(?:[（(]\s*(\d+(?:\.\d+)?)\s*[）)]|\s(\d+\.\d{1,3}))", t):
        line = m.group(1)
        claimed = float(m.group(2) or m.group(3))
        real = P.get(line)
        if real is None:
            add("phantom_line", "写了 MA%s=%s，但数据里没有 MA%s" % (line, claimed, line))
        elif abs(real - claimed) > TOL_VAL:
            add("stale_line", "文字写 MA%s=%s，真实 %.2f" % (line, claimed, real))

    # ---- 3) 「MAx 上方 / 下方 / 附近」必须与现价真实位置一致 ----
    for m in _MA_ANY.finditer(t):
        line = m.group(1)
        real = P.get(line)
        if real is None or price is None:
            continue
        head = t[max(0, m.start() - 14): m.start()]
        tail = t[m.end(): m.end() + 30]
        # 去掉紧跟的「（27.51）」
        tail2 = re.sub(r"^\s*[（(]\s*\d+(?:\.\d+)?\s*[）)]", "", tail)
        side, pct = None, None
        mm = re.match(r"^\s*(下方|上方|附近)\s*(?:(\d+(?:\.\d+)?)\s*%)?", tail2)
        if mm:
            side = mm.group(1)
            pct = float(mm.group(2)) if mm.group(2) else None
        elif re.search(r"(?:已)?站上\s*$", head):
            side = "上方"
        elif re.search(r"跌破\s*$", head) and not re.search(r"MA\d+\s*已?跌破\s*$", head):
            side = "下方"
        if side is None:
            continue
        # 未来条件句不下判断（「反弹到 MA5 上方再减」不是对当下的陈述）
        if _COND_RE.search(head) and not re.search(r"已?(?:站上|压在)\s*$", head):
            continue
        gap = (price / real - 1) * 100.0
        if side == "下方" and gap > 0:
            add("side_wrong", "说「MA%s 下方」，实际现价高出 %+.2f%%" % (line, gap))
        elif side == "上方" and gap < 0:
            add("side_wrong", "说「MA%s 上方」，实际现价低 %.2f%%" % (line, abs(gap)))
        elif side == "附近" and abs(gap) > NEAR_PCT:
            add("near_wrong", "说「MA%s 附近」，实际相差 %+.2f%%" % (line, gap))
        if pct is not None and abs(abs(gap) - pct) > TOL_PCT:
            add("pct_wrong", "说 %s %s%%，实际 %.2f%%" % (side, pct, abs(gap)))

    # ---- 4) 「高出 8.0% / 低于 3.2%」：按最近一条均线复算 ----
    for m in re.finditer(r"(?:高出|低于)\s*(\d+(?:\.\d+)?)\s*%", t):
        line = _nearest_line(t, m.start())
        if not line:
            continue
        real = P.get(line)
        if real is None or price is None:
            continue
        gap = abs((price / real - 1) * 100.0)
        if abs(gap - float(m.group(1))) > TOL_PCT:
            add("pct_wrong", "说「%s%s%%」，按 MA%s 实算 %.2f%%"
                % (m.group(0), "", line, gap))

    # ---- 5) 均线方向 ----
    # ⚠️ 只有「当下陈述」才校验：「MA5 正在上翘（+0.34）」「MA5 还在往下弯」。
    #    「① 站回 MA5 上方 ② MA5 上翘 ③ 放量」是**接回条件清单**（要求它上翘才接回），
    #    不是对此刻的描述。2026-11-11 首版没区分这两种，实测误报 525 条，把接回条件
    #    整条从推送里删掉了 —— 闸门的误杀和漏放一样有害。
    if slope is not None:
        if (re.search(r"MA5\s*(?:正在|已经|已)上翘|MA5\s*上翘\s*[（(]\s*[+-]", t)
                and slope < -SLOPE_EPS):
            add("slope_wrong", "说 MA5 上翘，实际斜率 %+.3f（往下）" % slope)
        if (re.search(r"MA5\s*(?:还在|仍在|已经|已)往下弯|MA5\s*往下弯\s*[（(]", t)
                and slope > SLOPE_EPS):
            add("slope_wrong", "说 MA5 往下弯，实际斜率 %+.3f（上翘）" % slope)

    # ---- 6) 均线排列 ----
    if ma5 and ma10 and ma20:
        bear, bull = ma5 < ma10 < ma20, ma5 > ma10 > ma20
        if re.search(r"空头排列|依次向下|依次压低", t) and not bear:
            add("order_wrong", "说空头排列，实际 MA5 %.2f/MA10 %.2f/MA20 %.2f"
                % (ma5, ma10, ma20))
        if re.search(r"多头排列|依次向上", t) and not bull:
            add("order_wrong", "说多头排列，实际 MA5 %.2f/MA10 %.2f/MA20 %.2f"
                % (ma5, ma10, ma20))

    # ---- 7) 20 日区间上下沿的数值 ----
    if P["lo20"] is not None:
        for m in re.finditer(r"下沿\s*(\d+(?:\.\d+)?)", t):
            if abs(float(m.group(1)) - P["lo20"]) > TOL_VAL:
                add("stale_line", "文字写下沿 %s，真实 %.2f" % (m.group(1), P["lo20"]))
    if P["hi20"] is not None:
        for m in re.finditer(r"上沿\s*(\d+(?:\.\d+)?)", t):
            if abs(float(m.group(1)) - P["hi20"]) > TOL_VAL:
                add("stale_line", "文字写上沿 %s，真实 %.2f" % (m.group(1), P["hi20"]))

    # ---- 7b) 主跌波段 0.5 反抽位（写「0.5 位（X）」时 X 必须真等于 half_retrace）----
    _half = P.get("half")
    if _half is not None:
        for m in re.finditer(r"0\.5\s*位\s*[（(]\s*(\d+(?:\.\d+)?)\s*[）)]", t):
            if abs(float(m.group(1)) - _half) > TOL_VAL:
                add("stale_line", "文字写 0.5 位 %s，真实 %.2f" % (m.group(1), _half))
    elif re.search(r"0\.5\s*位\s*[（(]", t):
        add("phantom_line", "写了 0.5 位（X），但数据里没有 half_retrace")

    # ---- 7c) 跌停价（写「跌停价（X）」时 X 必须真等于 limit_dn_px）----
    _ldn = P.get("ldn")
    if _ldn is not None:
        for m in re.finditer(r"跌停价\s*[（(]\s*(\d+(?:\.\d+)?)\s*[）)]", t):
            if abs(float(m.group(1)) - _ldn) > TOL_VAL:
                add("stale_line", "文字写跌停价 %s，真实 %.2f" % (m.group(1), _ldn))
    elif re.search(r"跌停价\s*[（(]", t):
        add("phantom_line", "写了跌停价（X），但数据里没有 limit_dn_px")

    # ---- 8) 同一句里方向自相矛盾 ----
    if price is not None and ma5 is not None:
        says_above = bool(re.search(r"站上\s*MA5|MA5\s*[（(][\d.]+[）)]\s*上方", t))
        says_below = bool(re.search(r"MA5\s*[（(][\d.]+[）)]\s*下方|压在\s*MA5", t))
        if says_above and says_below:
            add("self_contradict", "同一段里既说「站上 MA5」又说「MA5 下方」")
    return bad


def check_trend(tr, px=None):
    """趋势结论本身的事实校验（label + why + key）。"""
    bad = []
    if not isinstance(tr, dict):
        return bad
    P = px if isinstance(px, dict) and "5" in px else _pxmap(tr.get("px"), px)
    price, ma5, ma10, slope = P["price"], P["5"], P["10"], P["slope"]
    key = str(tr.get("key") or "")
    label = str(tr.get("label") or "")
    if price is not None and ma5 is not None:
        gap = (price / ma5 - 1) * 100.0
        if key == "up" and gap < 0:
            bad.append({"rule": "concl_wrong", "where": "trend.key",
                        "detail": "结论说上行，但现价比 MA5 低 %.2f%%" % abs(gap)})
        # 002436 的错法：站上 MA5 两成以上 + MA5 上翘 + 已站上 MA10，还判「下跌」
        if (key == "down" and gap >= 2.0 and (slope or 0) >= 0
                and ma10 is not None and price >= ma10):
            bad.append({"rule": "concl_wrong", "where": "trend.key",
                        "detail": ("结论说下跌，但现价高出 MA5 %.2f%%、MA5 斜率 %+.3f、"
                                   "且已站上 MA10 %.2f" % (gap, slope or 0, ma10))})
        if ma10 is not None and "站上 MA10" in label and price < ma10:
            bad.append({"rule": "concl_wrong", "where": "trend.label",
                        "detail": "标题说站上 MA10，实际低 %.2f%%"
                                  % abs((price / ma10 - 1) * 100)})
    bad += check_text((label or "") + "。" + (tr.get("why") or ""), P, "trend")
    return bad


# ---------------------------------------------------------------- 降级文案
def _rel_to(price, line, name):
    """用真实数值拼一句绝不会错的相对位置话。"""
    if price is None or line is None:
        return ""
    gap = (price / line - 1) * 100.0
    if abs(gap) < 0.5:
        return "现价贴着 %s（%.2f）" % (name, line)
    return "现价在 %s（%.2f）%s %.1f%%" % (
        name, line, "上方" if gap > 0 else "下方", abs(gap))


def _neutral_trend(P, old=None):
    if P["price"] is None:
        return {"key": "unknown", "label": "趋势待确认", "tone": "unknown",
                "why": "均线还没取到，先刷新一次再看。", "px": (old or {}).get("px")}
    parts = [_rel_to(P["price"], P["5"], "MA5"),
             _rel_to(P["price"], P["10"], "MA10"),
             _rel_to(P["price"], P["20"], "MA20")]
    why = "；".join([x for x in parts if x]) + "。"
    if P["slope"] is not None:
        why += ("MA5 斜率 %+.3f（%s）。"
                % (P["slope"], "上翘" if P["slope"] > 0 else
                   ("下弯" if P["slope"] < 0 else "走平")))
    why += "趋势结论以 K 线图为准，动作按现价与均线的实际位置定。"
    return {"key": "unknown", "label": "趋势读数以最新 K 线为准", "tone": "unknown",
            "why": why, "px": (old or {}).get("px")}


HEAD_SAFE = ("读数刚刷新：先看现价与 MA5/MA10 的实际位置再定动作，"
             "不追涨、不摊平、不满仓。")
ITEM_DROPPED = ("<b>有 %d 条提示与最新行情不一致，系统已自动隐藏</b>"
                "（文案自检拦下：宁可不说，也不给错数）。"
                "点「🔄 刷新监测」重取后再看。")


# ---------------------------------------------------------------- 出口闸门
def guard_trend(tr, it=None):
    """趋势卡出口审计：有违例 → 整卡换成只用真实数值拼的中性句。"""
    if not isinstance(tr, dict):
        return tr
    P = _pxmap(tr.get("px"), it)
    bad = check_trend(tr, P)
    if not bad:
        return tr
    _record(bad)
    return _neutral_trend(P, tr)


def guard_guide(g, it=None):
    """操作方案出口审计（页面 + 推送共用）。

    幂等：已经净化过的再过一次不会有新违例。
    """
    if not isinstance(g, dict):
        return g
    P = _pxmap((g.get("trend") or {}).get("px"), it)
    bad = []

    # 趋势卡
    tr = g.get("trend")
    if isinstance(tr, dict):
        b = check_trend(tr, P)
        if b:
            bad += b
            g["trend"] = _neutral_trend(P, tr)

    # 处境块（含「现价 x」「成本 y」「浮亏 z%」）
    pos = g.get("pos")
    if isinstance(pos, dict):
        b = check_text(pos.get("text") or "", P, "pos")
        if b:
            bad += b
            pos["text"] = ("这只票的处境读数与最新行情不一致，已隐藏具体数字"
                           "（系统自检拦下）。点「🔄 刷新监测」重取后再看。")
            pos["tone"] = "unknown"

    # 动作正文
    act = g.get("act")
    if isinstance(act, dict):
        h = act.get("head") or ""
        b = check_text(h, P, "act.head")
        if b:
            bad += b
            act["head"] = HEAD_SAFE
            act["tone"] = "warn"
        kept, dropped = [], 0
        for x in (act.get("items") or []):
            bx = check_text(x, P, "act.items")
            if bx:
                bad += bx
                dropped += 1
            else:
                kept.append(x)
        if dropped:
            kept.append(ITEM_DROPPED % dropped)
        act["items"] = kept

    # 盯盘清单
    if isinstance(g.get("watch"), list):
        kept, dropped = [], 0
        for x in g["watch"]:
            bx = check_text(x, P, "watch")
            if bx:
                bad += bx
                dropped += 1
            else:
                kept.append(x)
        if dropped:
            kept.append("有 %d 条盯盘提示与最新行情不一致，已隐藏。" % dropped)
        g["watch"] = kept

    _record(bad)
    return g


PLAN_SAFE = ("这只票的分区读数与最新行情不一致，已隐藏（系统自检拦下）。"
             "点「🔄 刷新监测」重取后再看。")


def guard_plan(p, it=None):
    """盯盘区/观察区那张卡的出口审计：状态句、等候句里的价必须是真的。

    分区本身（zone/key）不做语义判断 —— 那是 t_plan 的判定，另有回归测试钉死
    「有卖出信号必在盯盘区」。这里只保证「卡上写的数字对得上行情」。
    幂等：净化过的再过一次不会有新违例。
    """
    if not isinstance(p, dict):
        return p
    P = _pxmap(it)
    bad = []
    for k in ("state", "wait"):
        v = p.get(k)
        if isinstance(v, dict):
            b = check_text(v.get("text") or "", P, "plan." + k)
            if b:
                bad += b
                v["text"] = PLAN_SAFE
                v["tone"] = "unknown"
    _record(bad)
    return p
