# -*- coding: utf-8 -*-
"""观察池分钟级盘中监测 + 微信推送（pushplus · 多学员版）

定位：watch.py 的常驻 companion 进程，只做三件事——
1. 交易时段内每 INTERVAL 秒调 watch.scan()（复用完整引擎，扫全部学员池，同代码只拉一次行情）
2. 从 scan 返回的 per_user hits/ups 里挑「值得推送的新事件」，按 (学员,日期,代码,事件) 去重
3. 按学员各自绑定的 pushplus token 推到各自微信：
   - legacy（旧版全局池/老师池）→ pushplus_token.txt 或环境变量 PUSHPLUS_TOKEN
   - 其他学员 uid → watch.bind_get(uid)（网页绑定写入 bindings.json，权限 0600）
   - 未绑定 token 的学员只扫描不推送（页面保鲜不受影响）

去重规则（防轰炸核心）：
- 同一学员、同一只股、同一天、同一事件只推一次：
  - hit   → 事件键 "hit"（A级/三关全过，做T买点出现）
  - up    → 事件键 "up:<新等级>"（C→B、B→A 各推一次，等级回落再升会再推）
- 跨日自动重置

稳健性：
- 任何异常都被捕获，进程永不主动退出（崩溃级兜底 sleep 后重入主循环）
- 单个学员 token 失效不影响其他学员推送
- 交易日判断每天只做一次（省接口），非交易日当天直接休眠
- token 热加载：网页绑定后下一轮自动生效，无需重启

CLI：
  python3 watch_monitor.py run            # 常驻运行（@reboot/手动都用这个）
  python3 watch_monitor.py once           # 跑一轮扫描+推送判定（调试用）
  python3 watch_monitor.py test-push      # 老师token（legacy）发测试消息
  python3 watch_monitor.py test-push <uid> # 指定学员的token发测试消息
  python3 watch_monitor.py status         # 查看去重状态
"""
import json
import os
import sys
import time
import traceback
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import watch  # noqa: E402  复用 scan/is_trading_day/_in_session/bind_get
import factguard  # noqa: E402  文案事实自检计数（拦下多少处、降级了多少）

TOKEN_FILE = os.path.join(BASE, "pushplus_token.txt")
STATE_FILE = os.path.join(BASE, "notify_state.json")
INTERVAL = int(os.environ.get("JT_MONITOR_INTERVAL", "120"))   # 扫描间隔秒
RETRY_WAIT = int(os.environ.get("JT_RETRY_WAIT", "90"))        # 失败补扫前等待秒
RETRY_ROUNDS = int(os.environ.get("JT_RETRY_ROUNDS", "2"))     # 补扫轮数上限
PUSHPLUS_URL = "http://www.pushplus.plus/send"
SITE = "https://saidao.yanming.site/jietuo/"

LEVEL_TEXT = {"A": "已满足做T条件(触发)", "B": "逼近最佳切入点",
              "C": "背离萌芽", "D": "未满足做T条件"}


def log(msg: str):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def get_token() -> str:
    """legacy（老师）token：环境变量优先，其次 pushplus_token.txt"""
    tok = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if tok:
        return tok
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    return line
    except Exception:
        pass
    return ""


def token_for(uid: str) -> str:
    """按学员取 token：legacy 用老师token，其他学员用各自绑定"""
    uid = watch.clean_uid(uid)
    if uid == watch.LEGACY_UID:
        return get_token()
    rec = watch.bind_get(uid)
    return (rec or {}).get("token", "")


# ---------------- 去重状态 ----------------
def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("date") == time.strftime("%Y-%m-%d"):
            d.setdefault("pushed", {})
            return d
    except Exception:
        pass
    return {"date": time.strftime("%Y-%m-%d"), "pushed": {}}   # 跨日重置


def save_state(d: dict):
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        log(f"状态保存失败（不影响监测）：{e}")


def already_pushed(st: dict, uid: str, code: str, key: str) -> bool:
    return key in st["pushed"].get(uid, {}).get(code, [])


def mark_pushed(st: dict, uid: str, code: str, key: str):
    st["pushed"].setdefault(uid, {}).setdefault(code, []).append(key)
    save_state(st)


# ---------------- pushplus ----------------
def pushplus(token: str, title: str, content: str) -> bool:
    body = json.dumps({
        "token": token, "title": title, "content": content,
        "template": "html",
    }).encode("utf-8")
    req = urllib.request.Request(
        PUSHPLUS_URL, data=body,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        resp = json.loads(r.read().decode("utf-8", "ignore"))
    ok = resp.get("code") == 200
    if not ok:
        log(f"pushplus 返回异常：{resp}")
    return ok


def fmt_item(s: dict) -> str:
    """单只标的的推送正文（html 片段）"""
    g = s.get("gates") or {}
    gates = f"{g.get('passed', 0)}/3关"
    rows = [
        f"<b>{s.get('name','')}({s.get('code','')})</b>　"
        f"<span style='color:#c0392b'><b>{s.get('score','')}分 · {s.get('level','')}级</b></span>",
        f"三关进度：<b>{gates}</b>（破五{'✓' if g.get('g1') else '✗'} / "
        f"双背离{'✓' if g.get('g2') else '✗'} / 15分金叉{'✓' if g.get('g3') else '✗'}）",
        f"现价 {s.get('price','')} ｜ MA5 {s.get('ma5','')} ｜ 量能{'✓' if s.get('vol_ok') else '✗'}",
        f"信号时间：{s.get('last_time','')} ｜ 数据源：{s.get('src','')}",
        f"<a href='{SITE}'>点此打开解套系统查看详情</a>",
    ]
    return "<br/>".join(rows)


def traj_line(tlog: list, cur_kind: str = "") -> str:
    """今日信号时间线（时间=行情K线时间，系统扫到时刻另注）
    按时间如实记录提示过的信号，不把两个信号连成「一轮做T」。"""
    nodes = watch.norm_tlog(tlog)
    if not nodes:
        return ""
    parts = []
    for e in nodes:
        cur = " ←本条" if cur_kind and (
            e.get("kind") == cur_kind or cur_kind in (e.get("evidence") or [])) else ""
        sn = ""
        if e.get("seen") and e.get("t") and watch._hm_diff(e["seen"], e["t"]) > 8:
            sn = f"<span style='color:#999;font-size:11px'>（系统{e['seen']}扫到）</span>"
        parts.append(f"<b>{e['t']}</b> {e['label']}{sn}{cur}")
    return " ｜ ".join(parts)


def action_summary(tlog: list) -> str:
    """今日信号小结：只陈述「哪几个时点发了什么」，不替学员配对成一轮T。

    战法内核（信号判据 / 三关 / 优先级）一概不动；系统只做反T（先减 → 接回）。
    「现在该怎么做」由 situation_block 按学员实际处境给出，不在这里下结论。
    """
    nodes = watch.norm_tlog(tlog)
    if not nodes:
        return ""
    parts = "、".join(f"{e['t']} {e['label']}" for e in nodes)
    return (f"今日提示过 <b>{len(nodes)} 个信号</b>：{parts}。"
            f"时间取自行情K线（信号在盘面上成立的时点），不是系统扫描时刻。")


def narrative(kind_tlog: str, tlog: list) -> str:
    """本条信号的白话说明：只讲这条信号本身，不倒推它属于哪一轮 T 的第几步。

    战法理论（正T/反T 是什么）见手册第一章，原文保留；这里只改系统对
    「当下这一次触发」的定性，不再自作主张替学员宣布做成了一轮 T。
    """
    if kind_tlog in ("fan_buy", "hit"):
        return ("<b>这是反T的第二步「接回」</b>：三关条件按判据成立（破五 / 5分钟双背离 / 15分钟金叉 / 评分≥70）。"
                "<b>接回前还要过两道闸</b>：① 现价要比你上方减仓的价位低 3% 以上（没价差就别接，白贴手续费）；"
                "② 破五要修复（站回 MA5 上方、MA5 上翘、放量）。两道都过再接等量，只过一道最多接 1/3。")
    if kind_tlog == "fan_sell":
        return ("<b>这是反T的第一步「先减」</b>：反抽到末端了——先用底仓卖一档，把仓位和风险降下来，不等背离硬扛。"
                "减下来的钱先拿着，别急着接回；要接必须比这次的减仓价更低。")
    if kind_tlog == "stop_loss":
        return ("技术离场（趋势破位 / 日内暴跌预警）只看K线形态和今日单日跌幅，与你的持仓成本无关——"
                "它同样是「先减一档」的理由，减完等跌稳再接回。")
    if kind_tlog == "zheng_sell":
        return ("<b>这是反T的第一步「先减」</b>：反弹到压力位 / 顶背离 / 价差已达标，先把底仓减掉一档——"
                "减的是你手里的底仓，不要求你之前加过仓；跌下来有 3% 以上价差再接回。")
    return ""


_TONE_COLOR = {"danger": "#b3121f", "warn": "#a8590a", "ok": "#1e7a43",
               "info": "#33414d", "unknown": "#7a6a58"}


def situation_block(it: dict, tlog: list = None) -> str:
    """推送正文里的「你现在该怎么办」：处境 → 明确动作 → 接下来盯什么。

    由 watch.situation_guide 生成，与页面同一个函数，口径不会打架。
    学员被套了不需要自己套战法，这里直接给动作和价位。
    """
    if not it:
        return ""
    try:
        g = watch.situation_guide(it, tlog or [])
    except Exception as e:
        log(f"situation_guide 失败 {it.get('code')}: {e}")
        return ""
    pos, act, w = g.get("pos") or {}, g.get("act") or {}, g.get("watch") or []
    tr = g.get("trend") or {}
    # 先报「当下什么趋势」再报处境：学员要的是「这只票现在适不适合做T」，不是一句到线就割
    tcol = {"down": "#b3121f", "range": "#c2660a",
            "up": "#1e7a43"}.get(tr.get("key"), "#7a6a58")
    temo = {"down": "📉", "range": "↔️", "up": "📈"}.get(tr.get("key"), "•")
    html = ""
    if tr.get("label"):
        # 2026-11-09 起不再显示任何止损线/止损价：只说趋势，浮亏在处境里报
        html += (f"<p style='margin:7px 0 3px;font-size:13.5px'>"
                 f"{temo} <b style='color:{tcol}'>当前趋势：{tr['label']}</b>"
                 f"<br/><span style='color:#6b5b46;font-size:12px'>{tr.get('why','')}</span></p>")
    pc = _TONE_COLOR.get(pos.get("tone"), "#33414d")
    html += (f"<p style='margin:7px 0 3px;font-size:13px;color:{pc}'>"
             f"<b>【{pos.get('tag','')}】</b>{pos.get('text','')}</p>")
    if act.get("head"):
        ac = _TONE_COLOR.get(act.get("tone"), "#1a1410")
        rows = "".join(f"<div>· {x}</div>" for x in (act.get("items") or []))
        html += (f"<p style='margin:7px 0 3px;font-size:14px;color:{ac}'>"
                 f"<b>🎯 {act['head']}</b></p>"
                 f"<div style='font-size:13px;line-height:1.75;color:#3d332a'>{rows}</div>")
    if w:
        rows = "".join(f"<div>· {x}</div>" for x in w)
        html += (f"<p style='margin:8px 0 2px;font-size:12.5px;color:#1c5f8f'>"
                 f"<b>接下来盯这几条：</b></p>"
                 f"<div style='font-size:12.5px;line-height:1.7;color:#33414d'>{rows}</div>")
    return html


def tlog_block(kind_tlog: str, tlog: list, it: dict = None) -> str:
    """推送里的「怎么操作 + 今日信号时间线」小节（html）"""
    line = traj_line(tlog, kind_tlog)
    html = situation_block(it, tlog) if it else ""
    if not it:
        nar = narrative(kind_tlog, tlog)
        if nar:
            html += (f"<p style='font-size:12.5px;color:#555;margin:3px 0'>"
                     f"👉 本条信号：{nar}</p>")
    if line:
        html += (f"<p style='font-size:12px;color:#666;margin-top:6px'>"
                 f"📅 今日信号（时间是行情K线时间）：{line}</p>")
    return html


def fmt_signal(s: dict, kind: str, tlog: list = None, it: dict = None) -> str:
    """单只标的的信号正文（html 片段）。

    战法内核里的四类信号名称与判据原文（rule）原样保留；这里只把
    「今天这轮是反T/正T」的系统判定去掉，各信号按独立信号陈述。
    """
    ts = s.get("t_signals") or {}
    box = {
        "sl": ("⚠️ 技术离场（趋势破位 / 日内暴跌）", "#c0392b", ts.get("stop_loss", {})),
        "fansell": ("🔴 反T第一步·先减（反抽到末端）", "#e67e22", ts.get("fan_sell", {})),
        "zsell": ("🔴 反T第一步·先减（反弹到位）", "#e67e22", ts.get("zheng_sell", {})),
        "fanbuy": ("🔵 反T第二步·接回", "#2980b9", ts.get("fan_buy", {})),
    }
    label, color, sig = box.get(kind, ("信号", "#333", {}))
    if not sig.get("active"):
        return ""
    trigs = "、".join(sig.get("triggers", [])) or "—"
    resns = "<br/>".join("· " + r for r in sig.get("reasons", [])) or "—"
    return (f"<p><b style='color:{color}'>{label}</b>　"
            f"<b>{s.get('name','')}({s.get('code','')})</b>　"
            f"{s.get('score','')}分 {s.get('level','')}级</p>"
            f"<p>触发条件：{trigs}</p>"
            f"<p style='font-size:13px;color:#444'>{resns}</p>"
            + tlog_block(TKEY.get(kind, kind), tlog or [], it)
            + f"<p style='font-size:12px;color:#c0392b'>📖 战法定义（该信号类型的一般说明，"
              f"不代表系统对今天的判定）：{sig.get('rule','')}</p>")


def build_and_push(uid: str, events: list, token: str):
    """把该学员本轮事件合并成一条消息推送（省额度、一次看完）"""
    if not events:
        return
    hit_items = [e for e in events if e["kind"] == "hit"]
    up_items = [e for e in events if e["kind"] == "up"]
    sl_items = [e for e in events if e["kind"] == "sl"]
    fs_items = [e for e in events if e["kind"] == "fansell"]
    fb_items = [e for e in events if e["kind"] == "fanbuy"]
    zs_items = [e for e in events if e["kind"] == "zsell"]

    if sl_items:
        title = f"⚠️技术离场·破位/暴跌 {len(sl_items)}只：" + \
                "、".join(f"{x['s'].get('name','')}({x['code']})" for x in sl_items[:3]) \
                + f" ｜ {sl_items[0].get('now', time.strftime('%H:%M'))}"
    elif hit_items:
        # 买点一律按「独立买点」发：不按当日是否先提示过卖，倒推成「反T接回」或「正T低吸」。
        # 战法判据照旧（三关全过才发），只把系统对这条信号的「配对结论」去掉。
        head = f"🔵 反T第二步·接回（三关全过）{len(hit_items)}只"
        title = head + "：" + \
                "、".join(f"{x['s'].get('name','')}({x['code']})" for x in hit_items[:3]) \
                + f" ｜ {hit_items[0].get('now', time.strftime('%H:%M'))}"
    elif fs_items:
        title = f"🔴反T先减·反抽末端 {len(fs_items)}只：" + \
                "、".join(f"{x['s'].get('name','')}({x['code']})" for x in fs_items[:3]) \
                + f" ｜ {fs_items[0].get('now', time.strftime('%H:%M'))}"
    elif fb_items:
        title = f"🔵 反T接回 {len(fb_items)}只：" + \
                "、".join(f"{x['s'].get('name','')}({x['code']})" for x in fb_items[:3]) \
                + f" ｜ {fb_items[0].get('now', time.strftime('%H:%M'))}"
    elif zs_items:
        title = f"🔴反T先减·反弹到位 {len(zs_items)}只：" + \
                "、".join(f"{x['s'].get('name','')}({x['code']})" for x in zs_items[:3]) \
                + f" ｜ {zs_items[0].get('now', time.strftime('%H:%M'))}"
    else:
        title = f"📈做T形态升级 {len(up_items)}只：" + \
                "、".join(f"{x['s'].get('name','')}({x['code']}) {x['from']}→{x['to']}"
                          for x in up_items[:3])

    parts = []
    if sl_items:
        parts.append("<h3 style='color:#c0392b'>⚠️ 技术离场 · 趋势破位 / 日内暴跌预警（与成本价无关）</h3>" +
                     "<hr/>".join(fmt_signal(x["s"], "sl", x.get("tlog"), x.get("it")) for x in sl_items))
    if hit_items:
        parts.append("<h3 style='color:#2980b9'>🔵 反T第二步 · 接回（破五 / 5分钟双背离 / 15分钟金叉 / 评分≥70）</h3>" +
                     "<hr/>".join(fmt_item(x["s"]) + tlog_block("hit", x.get("tlog"), x.get("it"))
                                  for x in hit_items))
    if fs_items:
        parts.append("<h3 style='color:#e67e22'>🔴 反T第一步 · 先减（反抽到末端）</h3>" +
                     "<hr/>".join(fmt_signal(x["s"], "fansell", x.get("tlog"), x.get("it")) for x in fs_items))
    if fb_items:
        parts.append("<h3 style='color:#2980b9'>🔵 反T第二步 · 接回</h3>" +
                     "<hr/>".join(fmt_signal(x["s"], "fanbuy", x.get("tlog"), x.get("it")) for x in fb_items))
    if zs_items:
        parts.append("<h3 style='color:#e67e22'>🔴 反T第一步 · 先减（反弹到位）</h3>" +
                     "<hr/>".join(fmt_signal(x["s"], "zsell", x.get("tlog"), x.get("it")) for x in zs_items))
    if up_items:
        parts.append("<h3>📈 形态升级</h3>" +
                     "<hr/>".join(
                         f"<p><b>{x['s'].get('name','')}({x['code']})</b>　"
                         f"{x['from']}级 → <b style='color:#c0392b'>{x['to']}级</b>"
                         f"　{LEVEL_TEXT.get(x['to'],'')}</p>" + fmt_item(x["s"])
                         for x in up_items))
    parts.append(f"<p style='color:#888;font-size:12px'>"
                 f"知远 · 解套做T系统 ｜ {time.strftime('%H:%M')} 自动监测</p>")

    try:
        ok = pushplus(token, title, "<br/>".join(parts))
        log(f"推送{'成功' if ok else '失败'}（{watch.clean_uid(uid)}）：{title}")
        if ok:
            st = load_state()
            for e in events:
                mark_pushed(st, uid, e["code"], e["key"])
    except Exception as e:
        log(f"推送异常（下一轮同事件仍会重试，{watch.clean_uid(uid)}）：{e}")


# ---------------- 主流程 ----------------
# 优先级：技术离场(破位/日内暴跌) > 反T先减(反抽末端) > 反T先减(反弹到位) > 反T接回。
# （2026-11-09 起取消「持仓止损」一档，不再有按成本价触发的止损线。）
# 卖出类信号还活跃时，买入类信号一律让路（轨迹照记、不推送），
# 等卖出信号消失、趋势修复，买入信号才推。这是优先级让路机制，不构成一轮做T的配对。
PRIO_KIND = {"sl": 0, "fansell": 1, "zsell": 2, "fanbuy": 3, "hit": 4}
TKEY = {"sl": "stop_loss", "fansell": "fan_sell",
        "zsell": "zheng_sell", "fanbuy": "fan_buy", "hit": "hit"}


def dominant_tkey(s: dict) -> str:
    """当前快照下该股的最高优先级动作（'sl'/'fansell'/'zsell'/'fanbuy'/'hit'）"""
    ts = s.get("t_signals") or {}
    for tk, k in (("stop_loss", "sl"), ("fan_sell", "fansell"),
                  ("zheng_sell", "zsell"), ("fan_buy", "fanbuy")):
        if (ts.get(tk) or {}).get("active"):
            return k
    return "hit"


def pick_events(st: dict, scan_res: dict, uid: str) -> list:
    """从该学员的 scan 结果里挑「本轮值得推送的新事件」。

    两道闸门（防「又喊卖又喊买」的矛盾推送）：
    1. 让路闸门：候选事件优先级低于该股当前最高优先级动作 → 压制不推
       （不标已推：等卖出信号消失，买入信号自然补推；这是优先级让路，不是配对）
    2. 去重闸门：同 (学员,代码,事件) 当天只推一次（沿用原机制）
    两条信号都按各自判据独立触发，不按时间先后配成一轮做T。"""
    pool = watch.load(uid)
    tlogs = watch.tlog_today(uid)
    now_hm = time.strftime("%H:%M")
    mine = (scan_res.get("per_user") or {}).get(watch.clean_uid(uid)) or {}
    cands = []
    for code in mine.get("stoploss", []):
        cands.append({"code": code, "kind": "sl", "key": "sl"})
    for code in mine.get("fansells", []):
        cands.append({"code": code, "kind": "fansell", "key": "fansell"})
    for code in mine.get("zhengsells", []):
        cands.append({"code": code, "kind": "zsell", "key": "zsell"})
    for code in mine.get("fanbuys", []):
        cands.append({"code": code, "kind": "fanbuy", "key": "fanbuy"})
    for code in mine.get("hits", []):
        cands.append({"code": code, "kind": "hit", "key": "hit"})
    for u in mine.get("ups", []):
        key = f"up:{u.get('to')}"
        cands.append({"code": u["code"], "kind": "up", "key": key,
                      "from": u.get("from"), "to": u.get("to")})
    events = []
    for e in cands:
        it = watch.find(pool, e["code"])
        s = (it and it.get("summary")) or {}
        if not s:
            continue
        # 🚨 第三道锁：推送是最后一道出口，这里**不信任**摘要里算好的 active。
        #    拿摘要自带的今日实况（昨收 / 均价 / 当日最低 / K线根数 / 日期）再复核一遍；
        #    过不了就一条都不推。学员收到微信就会照着做，这条不能省。
        if e["kind"] in ("sl", "fansell", "zsell"):
            _why = watch.sell_block_reason(s)
            if _why:
                log(f"⛔ 卖出拦截：{e['code']} {e['kind']} 未过减仓前复核（{_why}）→ 不推送")
                continue
        # 2026-11-09 起「做T页」= 有底仓、只是不填成本（同一套反T），
        # 卖出信号对它照样是「先减一档」，所以不再按 mode 过滤卖出事件。
        e["s"] = s
        pr = PRIO_KIND.get(e["kind"])
        if pr is not None:
            dom = dominant_tkey(s)
            if PRIO_KIND.get(dom, 9) < pr:
                log(f"让路压制：{e['code']} 当前最高优先级是 {dom}，"
                    f"{e['kind']} 信号只记轨迹不推送")
                continue
        if already_pushed(st, uid, e["code"], e["key"]):
            continue
        e["now"] = now_hm
        e["tlog"] = tlogs.get(e["code"], [])
        # 组装 guide 需要的处境字段（成本来自池子，浮亏由 summarize 直接算出，不带任何止损线）
        e["it"] = {**s, "cost": (it or {}).get("cost"),
                   "cost_pnl": s.get("cost_pnl"),
                   "mode": (it or {}).get("mode") or "jietuo",
                   "tlog": e["tlog"]}
        events.append(e)
    return events


def trading_day_ok(cache: dict) -> bool:
    """交易日判断每天缓存一次（9:31 后才有当日5分钟线，之前默认按工作日放行）"""
    today = time.strftime("%Y-%m-%d")
    if cache.get("date") == today:
        return cache["ok"]
    ok = watch.is_trading_day()
    cache.update({"date": today, "ok": ok})
    log(f"交易日判定：{'是' if ok else '否'}")
    return ok


def _probe_ok() -> bool:
    """单发探测：腾讯惩罚盒（501）没退干净就绝不硬冲，保护出口 IP。
    探测前先清掉域名熔断标记——那是失败扫描留下的过期情报，探测要给每个域名公平机会。"""
    from engine import data_fetch as dt
    for h in dt.TX_KLINE_HOSTS:
        dt._host_clear(h)
    try:
        df = dt._tx_rows("000001", False, "day", 3)
        return df is not None and len(df) > 0
    except Exception:
        return False


# 🚨 惩罚退避（2026-11-27）：失败率过高的扫描轮次之后，绝不按 INTERVAL 硬冲下一轮——
#    每 2 分钟几百个请求会把腾讯惩罚盒永久续期（11:07 扫到一半被封、11:09 再扫再封的教训）。
#    退避期内每轮只做单发探测，探测通过才恢复全量扫描。
BACKOFF_WAIT = int(os.environ.get("JT_BACKOFF_WAIT", "900"))   # 退避秒数（默认 15 分钟）
_BACKOFF = {"until": 0.0}


def _dispatch(res) -> tuple:
    """把一轮扫描结果按学员挑事件并推送；返回 (pushed, skipped)。
    已推过的事件由 mark_pushed 去重，补扫重复命中不会造成二次推送。"""
    st = load_state()
    pushed, skipped = 0, []
    for uid in (res.get("per_user") or {}):
        events = pick_events(st, res, uid)
        if not events:
            continue
        token = token_for(uid)
        if token:
            build_and_push(uid, events, token)
            pushed += 1
        else:
            skipped.append(uid)
            log(f"学员 {uid} 检测到 {len(events)} 个事件，但未绑定 pushplus token，跳过推送")
    return pushed, skipped


def _log_tier() -> None:
    """漏斗开启时，每轮记一行：多少只进池、多少只屏外、请求省了多少。

    只记日志，不参与任何判断。漏斗自身出异常不能影响这一轮扫描，
    所以整段吞掉异常。
    """
    try:
        rep = watch.tier_report()
        stat = rep.get("stat") or {}
        seen = int(stat.get("seen") or 0)     # 本轮参与筛查的票
        picked = int(stat.get("picked") or 0)  # 本轮真正拉行情的票
        out = max(0, seen - picked)
        log(f"漏斗：筛查 {seen} 只 → 拉行情 {picked} 只（入池 {rep.get('pool_size') or 0} 只，"
            f"屏外 {out} 只；省下约 {out * 5} 个 K 线请求）")
        if stat.get("fallback"):
            log("⚠️ 入口筛查失败率过高，曾自动退回全量扫描（fail-safe，共 %d 轮）"
                % int(stat.get("fallback") or 0))
    except Exception as e:  # noqa: BLE001
        log(f"漏斗状态打印失败（不影响扫描）：{e}")


def cycle(tdcache: dict) -> dict:
    """跑一轮：交易日检查 → 扫全部学员池 → 逐学员挑事件 → 逐学员推送"""
    if not watch._in_session():
        return {"skipped": "非交易时段"}
    if not trading_day_ok(tdcache):
        return {"skipped": "非交易日"}
    # 惩罚退避：上一轮失败率高 → 退避期内只探测不扫描；探测通过立即恢复
    if time.time() < _BACKOFF["until"]:
        if _probe_ok():
            _BACKOFF["until"] = 0.0
            log("惩罚退避结束：探测通过，恢复全量扫描")
        else:
            left = int(_BACKOFF["until"] - time.time())
            log(f"惩罚退避中（剩 {left}s）：单发探测未通过，本轮不扫描（封禁期静默等待自愈）")
            return {"skipped": "惩罚退避中"}
    # 两级漏斗（JT_TIER=1，2026-11-27 上线）：入口筛查零 K 线 → 只对够格的票拉真 K 线，
    # 这是 1200~2000 学员容量的正解（实测合格率 17.5%，每轮 ≈735 请求 ≈6.1 请求/秒）。
    # 漏斗任何异常自己会退回全量 scan()（tier_pick 内置 fail-safe）——绝不漏信号。
    if getattr(watch, "TIER_ON", False):
        scan_res = watch.scan_tiered(progress=lambda m: log(m))
        _log_tier()
    else:
        scan_res = watch.scan(progress=lambda m: log(m))
    pushed, skipped = _dispatch(scan_res)
    scanned_total = scan_res.get("scanned") or 0
    total_all = scanned_total + len(scan_res.get("errors") or [])
    if total_all and len(scan_res.get("errors") or []) / total_all >= 0.3:
        _BACKOFF["until"] = time.time() + BACKOFF_WAIT
        log(f"⚠️ 本轮失败率 {len(scan_res.get('errors') or [])}/{total_all} ≥30%，"
            f"进入 {BACKOFF_WAIT}s 惩罚退避（退避期只做单发探测，不再硬冲）")
    # 🚨 失败自动补扫：本轮有票被腾讯惩罚盒掐掉（501）→ 等 RETRY_WAIT 秒、单发探测通了
    #    只补扫失败的票。2026-11-17 11:35 那轮 13 成功 26 失败，残局一直挂在学员页上；
    #    补扫把当天行情补齐，而不是等下一个扫描窗口。
    errs = list(scan_res.get("errors") or [])
    for attempt in range(1, RETRY_ROUNDS + 1):
        if not errs:
            break
        log(f"本轮 {len(errs)} 只取数失败（惩罚盒嫌疑），{RETRY_WAIT}s 后探测补扫（第 {attempt}/{RETRY_ROUNDS} 次）")
        time.sleep(RETRY_WAIT)
        if not _probe_ok():
            log("探测仍不通：惩罚期未过，本轮不补扫，等下一个间隔再试")
            break
        retry = watch.scan(codes_list=errs, progress=lambda m: log(m))
        _p, _s = _dispatch(retry)
        pushed += _p
        skipped += _s
        scanned_total += retry.get("scanned") or 0
        log(f"补扫完成：成功 {retry.get('scanned')} 只，仍失败 {len(retry.get('errors') or [])} 只")
        errs = list(retry.get("errors") or [])
    # 🚨 文案事实自检：本轮若有一条文案的数字/位置和真实行情对不上，闸门已把它降级成中性句。
    #    这里必须记录下来 —— 静默降级等于把系统写错话这件事藏起来了，日志是唯一证据。
    _fg = factguard.stats()
    if _fg.get("n"):
        log("⚠️ 文案事实自检拦下 %d 处：%s ｜ 样例：%s"
            % (_fg["n"], _fg.get("by_rule"),
               (_fg.get("last") or [{}])[0].get("detail", "")))
        factguard.reset()
    return {"scanned": scanned_total, "users": len(scan_res.get("per_user") or {}),
            "pushed_users": pushed, "no_token_users": skipped,
            "hits": scan_res.get("hits"), "ups": scan_res.get("ups")}


def run():
    tdcache = {}
    log(f"监测进程启动（多学员版）：间隔 {INTERVAL}s ｜ "
        f"老师token {'已配置' if get_token() else '未配置'}")
    while True:
        try:
            r = cycle(tdcache)
            if r.get("skipped"):
                # 非交易时段低频空转，降低 CPU
                time.sleep(60)
                continue
            log(f"本轮完成：{r.get('users')} 个学员池，扫描 {r.get('scanned')} 只，"
                f"推送 {r.get('pushed_users')} 人，"
                f"未绑定 {len(r.get('no_token_users') or [])} 人")
        except Exception as e:
            log(f"本轮异常（继续运行）：{e}\n{traceback.format_exc()}")
            time.sleep(30)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "run":
        run()
    elif cmd == "once":
        r = cycle({})
        print(json.dumps(r, ensure_ascii=False))
    elif cmd == "test-push":
        uid = sys.argv[2] if len(sys.argv) > 2 else watch.LEGACY_UID
        tok = token_for(uid)
        if not tok:
            if watch.clean_uid(uid) == watch.LEGACY_UID:
                print("未找到老师 token：请把 pushplus 的 token 写入 pushplus_token.txt"
                      "（一行纯 token）或设置环境变量 PUSHPLUS_TOKEN")
            else:
                print(f"学员 {uid} 未绑定 pushplus token（网页「绑定微信推送」里绑）")
            sys.exit(1)
        ok = pushplus(tok, "✅解套做T系统 · 推送链路测试",
                      f"如果你在微信看到这条消息，说明分钟级监测推送已打通。<br/>"
                      f"测试时间：{time.strftime('%Y-%m-%d %H:%M:%S')}<br/>"
                      f"<a href='{SITE}'>打开解套系统</a>")
        print("推送成功，请查收微信" if ok else "推送失败，请检查 token")
    elif cmd == "status":
        print(json.dumps(load_state(), ensure_ascii=False, indent=1))
    else:
        print("用法: python3 watch_monitor.py run | once | test-push [uid] | status")
