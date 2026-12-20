# -*- coding: utf-8 -*-
"""观察池 —— 学员自选股自动扫描（多学员分池版），判断是否满足做T条件并给出「升级提醒」

设计要点（全部基于真实行情，无任何虚构数据）：
- 存储：watchlist.json 升级为 {users: {uid: {items, last_scan, ...}}}，每个学员一个独立池子；
  旧版单池格式首次读取时自动整体迁移为 legacy 用户（数据不丢）
- 绑定：bindings.json（权限 0600）存每个学员的 pushplus token，前端只回显脱敏形式
- 扫描：复用 signal_engine.analyze 完整分析，保证池中评分与详情页评分完全一致；
  跨学员同代码只分析一次，结果按归属写回各池（几千学员也不放大行情请求量）
- 容错：单只失败不影响整池，逐只记录 error，下次扫描自动重试
- 判定：hit = 与 A 级完全同一规则（破五✓ 且 5分钟双背离 且 15分钟金叉 且 评分≥70）
        near = 未达标但已进入破五环境且（有背离 或 评分≥55）
        level_up = 本次等级高于上次等级（C→B、B→A 等），前端据此置顶高亮 + 提示音
- CLI：python3 watch.py scan [--force]   （服务器 cron 用，--force 忽略交易日判断；扫全部学员池）
"""
import json
import os
import stat
import hashlib
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

# 🚨 事实一致性闸门（fail-closed）：文案里说的每个数字/位置，出口前都拿真实行情复算一遍，
#    对不上就整段降级。起因是 2026-11-11 兴森科技「已站上 5 日线却被写成还在线下、下跌通道」，
#    那类错会给学员致命误判。闸门独立于文案逻辑，新加分支写错话也发不出去。
import factguard

STORE = os.path.join(BASE, "watchlist.json")
BIND_FILE = os.path.join(BASE, "bindings.json")
_lock = threading.RLock()   # 可重入：scan() 写回循环持锁时还会调 prefs_get/tlog（内部再拿锁）
_block = threading.Lock()

LEGACY_UID = "legacy"

LEVEL_ORDER = {"D": 0, "C": 1, "B": 2, "A": 3}
LEVEL_TEXT = {"A": "已满足做T条件", "B": "逼近最佳切入点",
              "C": "背离萌芽", "D": "未满足做T条件"}


# ---------------- 存储（多学员分池） ----------------
def _new_pool() -> dict:
    return {"items": [], "last_scan": "", "last_scan_date": "", "data_src": ""}


def load_store() -> dict:
    """读全量存储；旧版单池格式自动迁移为 legacy 用户（原文件内容不删不丢）"""
    if os.path.isfile(STORE):
        try:
            with open(STORE, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("users"), dict):
                return d
            if isinstance(d, dict) and "items" in d:
                # 旧版单池 → 整体迁移为 legacy
                d.pop("updated", None)
                return {"users": {LEGACY_UID: d}}
        except Exception:
            pass
    return {"users": {}}


def save_store(d: dict):
    d["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = STORE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STORE)


def clean_uid(uid: str) -> str:
    uid = str(uid or "").strip()
    uid = "".join(c for c in uid if c.isalnum() or c in "_-")[:40]
    return uid or LEGACY_UID


def load(uid: str = LEGACY_UID) -> dict:
    """读某个学员的池子（不存在则建空池）"""
    uid = clean_uid(uid)
    with _lock:
        st = load_store()
        p = st["users"].get(uid)
        if p is None:
            p = _new_pool()
            st["users"][uid] = p
            save_store(st)
        p.setdefault("items", [])
        return p


def save(uid: str, d: dict):
    uid = clean_uid(uid)
    with _lock:
        st = load_store()
        d["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        st["users"][uid] = d
        save_store(st)


def uids() -> list:
    """所有有股票的学员 uid"""
    st = load_store()
    return [u for u, p in st["users"].items() if p.get("items")]


def find(d: dict, code: str):
    for it in d["items"]:
        if it["code"] == code:
            return it
    return None


# ---------------- 风险偏好（只影响日内暴跌灵敏度与量比/价差，不再决定任何止损线） ----------------
RISK_LEVELS = ("conservative", "standard", "aggressive")
RISK_LABELS = {"conservative": "保守", "standard": "标准", "aggressive": "激进"}


def prefs_get(uid: str) -> str:
    """取学员风险档（默认 standard）"""
    uid = clean_uid(uid)
    with _lock:
        st = load_store()
        return (st.get("prefs") or {}).get(uid, {}).get("risk", "standard")


def prefs_save(uid: str, risk: str) -> dict:
    uid = clean_uid(uid)
    if risk not in RISK_LEVELS:
        risk = "standard"
    with _lock:
        st = load_store()
        st.setdefault("prefs", {})
        st["prefs"][uid] = {"risk": risk,
                            "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
        save_store(st)
    return {"risk": risk, "label": RISK_LABELS.get(risk, "标准")}


# ---------------- 当日信号轨迹（几点几分，如实记录各信号触发时刻） ----------------
# 学员反馈：同一只股同一天既报「买点」又报「减仓」，没时间脉络分不清先后。
# 解法：每类信号「当日首次触发」记下几点几分，按时间如实列出。
# 注意：时间线只作客观记录，系统不据此把两个信号配成「一轮正T/反T」——
# 每条信号各自按判据独立触发，是否做T由学员按战法自己判断。
TLOG_KINDS = {
    # 🚨 2026-11-09 用户拍板：取消「持仓止损 / 止损线」这一档，不再记、不再显示。
    #   历史数据里若还有 cost_stop 节点，norm_tlog 会把它从依据里剔除。
    "stop_loss": ("⚠️技术离场·破位/暴跌", "#b3121f"),
    "fan_sell": ("🔴反T减仓·反抽末端", "#a8520f"),
    "zheng_sell": ("🔴反T减仓·反弹到位", "#a8520f"),
    "fan_buy": ("🔵反T接回·第二步", "#1c5f8f"),
    "hit": ("🔵反T接回·三关全过", "#1c5f8f"),
}

# ---- 学员视角：一个时间点只做「一个动作」----
# 底层命中的是「规则」，不是「操作」。同一分钟命中三条卖出规则，学员也只需要做一次「卖」。
# 故按动作方向归并：SELL / BUY，同方向当日只留首次，其余同向规则只作为「判断依据」。
ACTION_OF = {
    "stop_loss": "SELL",
    "fan_sell": "SELL", "zheng_sell": "SELL",
    "fan_buy": "BUY", "hit": "BUY",
}
# 优先级从高到低（与 signal_engine / watch_monitor 的让路顺序一致）
SIGNAL_PRIO = ("stop_loss", "fan_sell", "zheng_sell", "fan_buy", "hit")
ACTION_LABEL = {"SELL": "⛔ 先减一档（反T第一步）", "BUY": "🔵 接回（反T第二步）"}
ACTION_WHY = {
    "SELL": "反弹到末端或破位时先卖一档，把钱腾出来，等回落再接回来——反T「先卖后接」的第一步。",
    "BUY": "回落到有价差、并且破五修复时接回同等数量——反T第二步；价差不够就不接。",
}


def norm_tlog(day: list) -> list:
    """把当日轨迹按「动作方向」归并成清晰的动作节点（读时归一化，兼容旧版每信号一条的数据）。

    输出 [{t, action, label, kind(主导), evidence:[同向命中的规则], firsts:{规则:首次时间}, price}]
    —— 旧数据里存的是 5 条独立信号（含旧名「强制止损」），这里全部收进 evidence，
    页面上只呈现 1~2 个动作节点，不再出现「同一分钟既卖三次又买两次」的混乱。
    """
    out = []
    for e in day or []:
        act = e.get("action") or ACTION_OF.get(e.get("kind"))
        if act not in ACTION_LABEL:
            continue
        t = e.get("t", "")
        k = e.get("kind")
        # 只保留仍在用的信号类别：历史数据里的 cost_stop（止损线那套）一律丢弃
        evs = [x for x in (e.get("evidence") or []) if x in TLOG_KINDS]
        if k in TLOG_KINDS and k not in evs:
            evs.append(k)
        if not evs:
            continue        # 依据只剩已取消的止损线 → 整条动作节点不再呈现
        node = next((x for x in out if x["action"] == act), None)
        if node is None:
            node = {"t": t, "action": act, "label": ACTION_LABEL[act],
                    "kind": k or "", "evidence": [], "firsts": {}, "price": e.get("price"),
                    "seen": e.get("seen") or ""}
            out.append(node)
        for kk in evs:
            if kk not in node["evidence"]:
                node["evidence"].append(kk)
            # 旧版一条信号一个时间；新版 firsts 已带全，取最早的那个
            ft = (e.get("firsts") or {}).get(kk) or t
            if ft and (kk not in node["firsts"] or ft < node["firsts"][kk]):
                node["firsts"][kk] = ft
        if t and t < node["t"]:
            node["t"] = t
        # seen = 系统首次扫到（只作辅助说明，不冒充信号发生时间）
        if e.get("seen") and (not node.get("seen") or e["seen"] < node["seen"]):
            node["seen"] = e["seen"]
        if not node.get("price") and e.get("price"):
            node["price"] = e["price"]
    for node in out:
        order = {k: i for i, k in enumerate(SIGNAL_PRIO)}
        node["evidence"].sort(key=lambda k: order.get(k, 99))
        # 主导信号 = 该动作里优先级最高的那条规则
        node["kind"] = node["evidence"][0] if node["evidence"] else ""
        node["why"] = ACTION_WHY[node["action"]]
    out.sort(key=lambda x: x["t"])
    # 旧版没做让路压制，历史上可能残留「同一分钟既记卖又记买」的脏数据。
    # 买卖不打架：同分钟的买入视为被卖出压制，不单列动作节点（命中规则仍留在依据里）；
    # 正常「先买后卖」的正T里两个动作时间不同，不受影响。
    sell_node = next((x for x in out if x["action"] == "SELL"), None)
    if sell_node:
        out = [x for x in out
               if not (x["action"] == "BUY" and x["t"] == sell_node["t"])]
    return out


def tlog_today(uid: str) -> dict:
    """{code: [当日动作节点]}，只含今天；读时按动作方向归一化（兼容旧数据）

    🔒 2026-11-09 晚·用户质问复旦张江后新增：**只做反T → 没有「先减」就没有「接回」**。
       当日只有买点、没有卖点的票（典型：今天才首次添加），轨迹里会冒出一个
       「🔵 接回（反T第二步）」的节点，学员会以为系统喊他买回去——其实他从没减过。
       归一化规则（norm_tlog）不动，只在读取入口把这种**无源 BUY** 节点滤掉。
    """
    uid = clean_uid(uid)
    today = time.strftime("%Y-%m-%d")
    with _lock:
        st = load_store()
        tl = (st.get("tlog") or {}).get(uid, {})
        out = {}
        for c, v in tl.items():
            if not v.get(today):
                continue
            day = norm_tlog(v.get(today) or [])
            if not any(n.get("action") == "SELL" for n in day):
                day = [n for n in day if n.get("action") != "BUY"]
            if day:
                out[c] = day
        return out


def _tlog_record_nolock(st: dict, uid: str, code: str, kind: str,
                        price=None, note: str = ""):
    """在已持有 _lock 的调用方里记录（scan 写回循环专用，避免重入死锁）。
    同一 (学员, 股票, 信号, 今天) 只记首次触发时间；重复触发返回 None。"""
    today = time.strftime("%Y-%m-%d")
    tl = st.setdefault("tlog", {}).setdefault(uid, {}).setdefault(code, {})
    day = tl.setdefault(today, [])
    if any(e.get("kind") == kind for e in day):
        return None
    e = {"t": time.strftime("%H:%M"), "kind": kind,
         "label": TLOG_KINDS.get(kind, (kind, "#666"))[0],
         "price": price, "note": note}
    day.append(e)
    # 只留今天与昨天，防存储无限膨胀
    yday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
    for k in list(tl.keys()):
        if k not in (today, yday):
            del tl[k]
    return e


def _kline_hm(kline_time) -> str:
    """信号对应的【行情K线时间】——真实数据时点。

    🚨 教训（2026-11-06）：早期版本直接拿 time.strftime("%H:%M") 当信号时间，
    那是「写库那一刻」，不是「信号在盘面上成立的那一刻」。于是同一轮扫描里
    命中的多只票全部被记成同一分钟（线上出现过 8 只票齐刷刷 14:28），
    学员看到「三只票同时卖、同时买」以为是系统乱发。
    行情时间才是可考证的事实：盘中扫描 = 当根5分钟K线，收盘后补扫 = 当日收盘K线。
    """
    s = str(kline_time or "")
    if len(s) >= 16 and s[4] == "-" and s[10] == " ":
        return s[11:16]
    return ""


def _hm_diff(a: str, b: str) -> int:
    """两个 HH:MM 之间的分钟差（用于判断「系统扫到」与「K线成立」差多久）"""
    try:
        ah, am = int(a[:2]), int(a[3:5])
        bh, bm = int(b[:2]), int(b[3:5])
        return abs((ah * 60 + am) - (bh * 60 + bm))
    except Exception:
        return 0


def _tlog_action_nolock(st: dict, uid: str, code: str, action: str,
                        dominant: str, evidence: list, price=None,
                        kline_time=None):
    """scan 写回循环专用：按「动作方向」记轨迹，同方向当日只记首次。

    evidence（同时命中的同向规则）只作为这个动作的判断依据，不另立动作节点；
    方向发生切换（卖→买 / 买→卖）才追加第二条，形成按时间排列的信号记录。
    这是客观记录，不代表两条信号构成一轮做T。

    两个时间分开记，绝不混用（混用就出现「多只票同一分钟」的假象）：
      t    = 信号所在行情K线时间（market time，可考证）
      seen = 系统首次扫到的时刻（observer time，只说明系统什么时候发现的）
    兼容线上旧版「每信号一条」的历史数据：用 norm_tlog 判断该方向是否已存在。
    """
    if action not in ACTION_LABEL:
        return None
    today = time.strftime("%Y-%m-%d")
    tl = st.setdefault("tlog", {}).setdefault(uid, {}).setdefault(code, {})
    day = tl.setdefault(today, [])
    hm_seen = time.strftime("%H:%M")            # 系统扫到
    hm_k = _kline_hm(kline_time) or hm_seen     # 行情K线（缺失才退回扫到时刻）
    if any(x["action"] == action for x in norm_tlog(day)):
        # 同方向已记过首次时间：只把新命中的依据补进去，不新增动作节点
        for e in day:
            act = e.get("action") or ACTION_OF.get(e.get("kind"))
            if act != action:
                continue
            ev = set(e.get("evidence") or [])
            ev.update(evidence)
            e["evidence"] = sorted(
                ev, key=lambda k: SIGNAL_PRIO.index(k) if k in SIGNAL_PRIO else 99)
            fs = e.setdefault("firsts", {})
            for k in evidence:
                fs.setdefault(k, hm_k)
            # 保留最早的扫到时刻
            if e.get("seen") and hm_seen < e["seen"]:
                e["seen"] = hm_seen
            elif not e.get("seen"):
                e["seen"] = hm_seen
        return None
    e = {"t": hm_k, "seen": hm_seen, "action": action, "kind": dominant,
         "label": ACTION_LABEL[action], "evidence": list(evidence),
         "firsts": {k: hm_k for k in evidence}, "price": price}
    day.append(e)
    yday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
    for k in list(tl.keys()):
        if k not in (today, yday):
            del tl[k]
    return e


def tlog_record(uid: str, code: str, kind: str, price=None, note: str = ""):
    """独立记录入口（服务器调试/补录用）"""
    uid = clean_uid(uid)
    with _lock:
        st = load_store()
        e = _tlog_record_nolock(st, uid, code, kind, price, note)
        if e:
            save_store(st)
        return e


# ---------------- 池子增删 ----------------
def set_cost(uid: str, code: str, cost) -> dict:
    """学员自填【持仓成本】（分批买入的加权均价；只用来算浮亏幅度，不设任何止损线，各人各票独立）。
    cost 传空/0/非数字表示清除。只认 0 < 价格 <= 100000，拒绝明显误填。"""
    uid = clean_uid(uid)
    code = str(code or "").strip()
    val = None
    if cost not in (None, "", 0, "0"):
        try:
            c = float(cost)
            if not (0 < c <= 100000):
                return {"ok": False, "error": "成本价请填 0 以上的数字，例如 12.36"}
            val = round(c, 3)
        except (TypeError, ValueError):
            return {"ok": False, "error": "成本价请填数字，例如 12.36"}
    with _lock:
        st = load_store()
        p = st["users"].get(uid)
        if p is None:
            return {"ok": False, "error": "观察池不存在，请先加入自选"}
        it = find(p, code)
        if it is None:
            return {"ok": False, "error": "这只票不在你的观察池里"}
        if val is None:
            it.pop("cost", None)
        else:
            it["cost"] = val
        save_store(st)
    return {"ok": True, "code": code, "cost": val}


def add(uid: str, code: str, name: str = None, mode: str = "jietuo") -> dict:
    """把一只票加进观察池。

    mode（2026-11-09 用户拍板：首页分两种用法）：
      jietuo = 解套模式：我手里有这只票、亏着，需要填持仓成本才能算解套方案
      profit = 做T盈利模式：只是盯盘做价差，不需要填成本，只看技术信号与买卖点
    """
    from engine import data_fetch as dt
    uid = clean_uid(uid)
    code, is_idx = dt.normalize_code(code)
    if not code:
        raise ValueError("请输入 6 位股票/指数代码，如 600519")
    md = "profit" if str(mode or "").strip().lower() in ("profit", "t", "zuot", "做t", "做T") else "jietuo"
    with _lock:
        st = load_store()
        p = st["users"].setdefault(uid, _new_pool())
        p.setdefault("items", [])
        it = find(p, code)
        if it:
            it["name"] = name or it.get("name") or code
            old_mode = it.get("mode") or "jietuo"
            if old_mode != md:
                # 两个页面完全分开后，同一只票只留一份档案、绝不跨页搬家：
                # 在「做T赚钱」页加一只已在「解套」页的票时，回 conflict 让前端提示去哪看，
                # 否则会把它从解套池里悄悄搬走、连持仓成本语义一起弄丢。
                return {**it, "conflict": old_mode}
            it["mode"] = md
        else:
            it = {"code": code, "name": name or dt.fetch_name(code, is_idx),
                  "added_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                  "mode": md,
                  "summary": None, "prev_level": None, "level_up": False,
                  "scanned_at": "", "error": None}
            p["items"].append(it)
        save_store(st)
    return it


def remove(uid: str, code: str) -> bool:
    uid = clean_uid(uid)
    with _lock:
        st = load_store()
        p = st["users"].get(uid)
        if not p:
            return False
        before = len(p["items"])
        p["items"] = [x for x in p["items"] if x["code"] != code]
        save_store(st)
    return len(p["items"]) < before


def codes(uid: str = LEGACY_UID, d: dict = None):
    d = d or load(uid)
    return [it["code"] for it in d["items"]]


def import_legacy(uid: str) -> dict:
    """把旧版全局池（legacy）的股票一键导入某个学员池（用于老用户首次打开新版本）"""
    uid = clean_uid(uid)
    with _lock:
        st = load_store()
        lg = st["users"].get(LEGACY_UID) or {}
        src = lg.get("items") or []
        if not src:
            raise ValueError("旧版观察池为空，无需导入")
        p = st["users"].setdefault(uid, _new_pool())
        p.setdefault("items", [])
        have = {it["code"] for it in p["items"]}
        n = 0
        for it in src:
            if it["code"] in have:
                continue
            p["items"].append(json.loads(json.dumps(it, ensure_ascii=False)))
            n += 1
        save_store(st)
    return {"imported": n, "state": state(uid)}


# ---------------- 微信推送绑定（pushplus token，按学员存） ----------------
def bind_masked(token: str) -> str:
    token = str(token or "")
    if len(token) > 10:
        return token[:4] + "****" + token[-4:]
    return "****"


def _bind_load() -> dict:
    try:
        with open(BIND_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("users"), dict):
            return d
    except Exception:
        pass
    return {"users": {}}


def _bind_save(d: dict):
    d["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = BIND_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, BIND_FILE)
    try:
        os.chmod(BIND_FILE, stat.S_IRUSR | stat.S_IWUSR)   # 0600 只属主可读写
    except Exception:
        pass


def bind_save(uid: str, token: str) -> dict:
    """保存/更新学员 token；以 token 作为稳定账户主键（p+md5 前12位），
    彻底根治浏览器 uid 漂移：同一 token 永远同一账户，与设备/浏览器无关。
    绑定同时把当前浏览器 uid 池 + legacy 旧池合并进账户池（去重、数据不丢），
    使学员自己加的票 + 老池子都归到绑定身份下，触发 T 点必推给自己。"""
    uid = clean_uid(uid)
    token = str(token or "").strip()
    if not (8 <= len(token) <= 80):
        raise ValueError("Token 长度不对：请回 pushplus 复制完整 Token 再粘贴")
    if any(c.isspace() for c in token):
        raise ValueError("Token 里混入了空格/换行，请重新复制粘贴")
    # 账户主键：token 哈希，稳定且与设备/浏览器无关 —— 根治 uid 漂移的根源
    acct = "p" + hashlib.md5(token.encode("utf-8")).hexdigest()[:12]
    with _block:
        st = load_store()
        # 归集来源：当前浏览器 uid 池 + legacy 旧池（老用户的票不丢）
        src_items = []
        for su in (uid, LEGACY_UID):
            p = st["users"].get(su)
            if p:
                src_items += list(p.get("items") or [])
        acct_pool = st["users"].setdefault(acct, _new_pool())
        acct_pool.setdefault("items", [])
        have = {it.get("code") for it in acct_pool["items"]}
        n = 0
        for it in src_items:
            c = it.get("code")
            if not c or c in have:
                continue
            acct_pool["items"].append(json.loads(json.dumps(it, ensure_ascii=False)))
            have.add(c); n += 1
        # 来源池清空（已合并，避免僵尸池被重复扫描），legacy 键保留
        if uid in st["users"]:
            st["users"][uid]["items"] = []
        if LEGACY_UID in st["users"]:
            st["users"][LEGACY_UID]["items"] = []
        save_store(st)
        bd = _bind_load()
        bd["users"][acct] = {"token": token,
                            "bound_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "from_uid": uid}
        _bind_save(bd)
    return {"bound": True, "masked": bind_masked(token),
            "bound_at": bd["users"][acct]["bound_at"],
            "acct_uid": acct, "merged": n}
def bind_get_with_key(uid: str):
    """按 uid 取绑定记录，并返回其账户主键（acct）。
    支持反向匹配：传入本机 uid（clean_uid 后）时，若它曾是某账户的绑定来源（from_uid），
    也能找回该账户 —— 这样微信清缓存后凭 cookie 里的旧本机 uid 仍能识别已绑定身份。"""
    uid = clean_uid(uid)
    with _block:
        bd = _bind_load()["users"]
        rec = bd.get(uid)
        if rec:
            return rec, uid
        for acct, rec in bd.items():
            if rec.get("from_uid") == uid:
                return rec, acct
    return None, None


def bind_get(uid: str):
    """取学员 token（仅服务器内部推送用）；未绑定返回 None。支持按本机 uid 反向找回。"""
    return bind_get_with_key(uid)[0]


def bind_remove(uid: str) -> bool:
    uid = clean_uid(uid)
    with _block:
        d = _bind_load()
        if uid in d["users"]:
            del d["users"][uid]
            _bind_save(d)
            return True
        # 反向匹配：本机 uid 对应某账户时，删该账户绑定
        for acct, rec in list(d["users"].items()):
            if rec.get("from_uid") == uid:
                del d["users"][acct]
                _bind_save(d)
                return True
    return False


def bind_status(uid: str) -> dict:
    rec, acct = bind_get_with_key(uid)
    if not rec:
        return {"bound": False}
    return {"bound": True, "masked": bind_masked(rec.get("token", "")),
            "bound_at": rec.get("bound_at", ""), "acct_uid": acct}


# ---------------- 扫描 ----------------
# 取消「持仓止损」后，priority 需要在去掉这一档后重新挑一条（文案与引擎保持同源）
_PRIO_TXT = (
    ("stop_loss", "⚠️ 技术离场：趋势破位或日内暴跌预警，先减一档，别在破位里扛（与成本价无关）"),
    ("fan_sell", "🔴 反T第一步·先减：反抽到末端，先减一档，等回落接回"),
    ("zheng_sell", "🔴 反T第一步·先减：反弹到位，先减一档，等回落接回"),
    # 买点只报「反T第二步」——系统不替学员判定它和某条卖出信号配成一轮反T
    ("fan_buy", "🔵 反T第二步·接回：回落有价差、破五修复，再接回同等数量"),
)

# 引擎 rule 原文里带「正T / 低吸加仓部分」的句子：系统 2026-11-09 起只做反T，
# 这些话会让学员以为还要先买后卖。只在呈现层换掉，engine 一字不动。
_RULE_OVERRIDE = {
    "zheng_sell": ("🔴 反T第一步·先减：反弹到短期压力 / 出现顶背离 / 价差已达标，"
                   "就把底仓减掉一档——减的是你手里的底仓，不要求你之前加过仓；"
                   "跌下来有 3% 以上价差、并且站回 MA5 再接回。"),
    "fan_buy": ("🔵 反T第二步·接回：先前在上方减掉的那一档，等它回落、"
                "现价比减仓位低 3% 以上、并且重新站回 MA5 上方放量，再接回同等数量；"
                "价差不够就不接，宁可空着等下一次反抽。"),
}

# 引擎 rule 原文里仍有一处「按成本价算的『持仓止损』是另一条独立信号」，
# 但 2026-11-09 起该信号已整套取消，这句话会让学员去找一条不存在的提醒。
# 只过滤呈现在页面/推送上的字符串，engine/signal_engine.py 一字不动（战法内核基线不变）。
_RULE_STALE = ("；按成本价算的『持仓止损』是另一条独立信号",)


# 引擎 reasons 原文里也带「正T / T出加仓部分 / 低吸加仓」字样（如
# 「反弹到位，T出加仓部分」「与正T买点同源——此前反T卖出的…」）。
# 🚨 2026-11-11 用户拍板：学员页面上不出现「正T」，因为学员会当成「要先去买」。
#    同样只在呈现层换词，engine 一字不动（战法内核基线不变）。
# 顺序有讲究：长句先换，否则「，T出」会先吃掉「，T出锁定」。
_REASON_FIX = (
    ("与正T买点同源——", ""),
    ("T出加仓部分", "先减一档"),
    ("，T出锁定", "，先减一档锁定价差"),
    ("，T出", "，先减一档"),
    ("低吸加仓", "底仓"),
)


def clean_rule(txt: str) -> str:
    """把规则原文里指向已下线信号的句子去掉（纯展示层净化）。"""
    if not isinstance(txt, str):
        return txt
    for frag in _RULE_STALE:
        txt = txt.replace(frag, "")
    return txt


def clean_reason(txt: str) -> str:
    """把判据原文里的「正T / T出加仓部分」换成反T口径（纯展示层换词）。"""
    if not isinstance(txt, str):
        return txt
    for a, b in _REASON_FIX:
        txt = txt.replace(a, b)
    return txt


def clean_tsig(ts):
    """统一把 t_signals 的 priority / rule / reasons 换成反T口径。

    🚨 只改展示层，不改判据：active / level / triggers 一根线都不动。
    观察池（summarize）与详情页（server.py）都必须走这一个函数，
    否则会出现「池子里说反T、点进去写正T」的两套口径。
    """
    if not isinstance(ts, dict):
        return ts
    ts.pop("cost_stop", None)
    ts["priority"] = next(
        (txt for k, txt in _PRIO_TXT if (ts.get(k) or {}).get("active")),
        "⚪ 无明确T动作：持有观望，按纪律等信号")
    for k, v in list(ts.items()):
        if not isinstance(v, dict):
            continue
        if "rule" in v:
            v["rule"] = _RULE_OVERRIDE.get(k) or clean_rule(v["rule"])
        if isinstance(v.get("reasons"), list):
            v["reasons"] = [clean_reason(r) for r in v["reasons"]]
    return ts


# ==================== 反T卖出硬闸（fail-closed，默认关死） ====================
# 🚨 2026-11-09 事故（兴森科技 002436）：
#    09:25 首扫，系统在 09:35 记了一条「先减一档」，减仓位 25.90。
#    而那一刻现价 25.58，昨收 25.65 —— 还在水下，全天最高 27.72 出现在 10:30 之后。
#    两个原因叠在一起：
#      ① 15 分钟数据还只到昨天（昨日收盘前是「KDJ 顶背离 + 死叉」），
#         这条**昨天的形态**被当成了**今天开盘的卖出依据**；
#      ② 「达标价差」判据自「5 分钟近期低点」起算：开盘砸到 25.07 再拉回 25.58
#         就是 +2.03% ≥ 2% —— 于是「没涨也反弹到位」。
#
# 🚨 2026-11-09 用户追责后加固（本段代码的立身之本）：
#    「如果学员按照你提醒的来操作，那就是非常大的亏损了，所以这种问题不能再次出现，必须完全掐灭。」
#    上一版的问题不是判据不够严，而是**方向反了**：取不到数据时 `_session_stats` 返回 {},
#    `revert_gate` 就当成「没触发 → 放行」。数据一断、一行代码写错，闸门就自动打开。
#    现在改成 fail-closed：**拿不出证据证明「现在确实在反弹里」，就一律不许喊减。**
#    五道锁，任何一道过不去，卖出信号连 active 都不会有：
#      锁① 数据可信   —— 5分钟K线必须是今天的、根数够、现价与最后K线对得上
#      锁② 开盘成形   —— 09:30–10:00 一律不动手
#      锁③ 必须在水上 —— 现价 < 昨收 → 今天没涨，减了就是卖飞
#      锁④ 站上均价   —— 现价 < 当日均价 → 只是低开修复，不是真反抽
#      锁⑤ 反抽够深   —— 距当日最低 < 2% → 空间不够一轮价差
#    引擎判据（engine/signal_engine.py）一根线都不动；这里只决定「这条信号现在能不能当动作」。

SELL_KEYS = ("stop_loss", "fan_sell", "zheng_sell")

SESSION_OPEN_END = "10:00"      # 开盘后多久才算形态成形
MIN_BARS = 6                    # 5分钟K线至少 6 根（≈10:00）
MIN_REBOUND_PCT = 2.0           # 距当日最低至少反弹这么多，才够一轮价差
MAX_PX_SKEW = 0.02              # 日报价与最后K线收盘价允许的最大偏差
MAX_ABS_DAY_PCT = 31.0          # 涨跌幅超出交易所极限 → 数据必错
SAFETY_LOG = os.path.join(BASE, "safety.log")


def _px(v):
    """价格显示：两位小数，缺值给「—」"""
    try:
        return "%.2f" % float(v)
    except (TypeError, ValueError):
        return "—"


def _safety_log(tag: str, msg: str):
    """安全事件只追加、不抛异常（写日志失败不能影响主流程）。"""
    try:
        with open(SAFETY_LOG, "a", encoding="utf-8") as f:
            f.write("%s\t%s\t%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), tag, msg))
    except Exception:
        pass


def _session_stats(res: dict) -> dict:
    """取今日实况：昨收 / 当日均价 / 当日最低 / 已走几根5分钟 / 数据是否可信。

    🚨 关键改动：返回的 `ok` 表示**数据是否足以支撑一个卖出判断**。
       取不到、不是今天的、价格对不上 → ok=False，闸门随即全部关闭（fail-closed）。
       旧版这里异常时返回 {}，下游当「没触发」直接放行 —— 那个口子已经堵死。
    """
    st = {"ok": False, "why": [], "hm": "", "bar_date": "", "bars": 0,
          "pre_close": None, "vwap": None, "low": None,
          "price": None, "bar_close": None, "day_pct": None}
    try:
        m5 = res["m5"]["df"]
        if m5 is None or not len(m5):
            st["why"].append("没有5分钟K线")
            return st
        t_last = m5["time"].iloc[-1]
        today = time.strftime("%Y-%m-%d")
        st["hm"] = (t_last.strftime("%H:%M") if hasattr(t_last, "strftime")
                    else _kline_hm(t_last))
        st["bar_date"] = str(t_last)[:10]
        try:
            st["bar_close"] = float(m5["close"].iloc[-1])
        except Exception:
            pass

        same_day = st["bar_date"] == today
        if not same_day:
            # 行情没更新（跨日 / 源挂了 / 停牌）——这时候任何"今天"的判断都是假的
            st["why"].append("5分钟K线最后时间是 %s，不是今天" % st["bar_date"])
        else:
            td = m5[m5["time"].dt.strftime("%Y-%m-%d") == today]
            st["bars"] = int(len(td))
            vol = float(td["volume"].sum() or 0)
            if vol > 0:
                st["vwap"] = float((td["close"] * td["volume"]).sum() / vol)
            else:
                # 有K线却全天零成交 → 数据不对，均价算不出来。绝不能因此跳过「站上均价」这道锁
                st["why"].append("当日成交量为0，算不出均价")
            try:
                st["low"] = float(td["low"].min()) if "low" in td else float(td["close"].min())
            except Exception:
                st["low"] = None
            if not st["low"]:
                st["why"].append("当日最低价缺失")

        closes = res["daily"]["daily_tail"]["close"]
        # 日线最后一根就是今天 → 昨收取倒数第二根；日线还没今天 → 昨收就是最后一根
        st["pre_close"] = float(closes.iloc[-2] if same_day and len(closes) >= 2
                                else closes.iloc[-1])
        st["price"] = float(res["daily"]["close"])
    except Exception as e:
        st["why"].append("行情字段读不出来（%s）" % type(e).__name__)
        return st

    price, pre, bc = st["price"], st["pre_close"], st["bar_close"]
    if not price or price <= 0:
        st["why"].append("现价无效")
    if not pre or pre <= 0:
        st["why"].append("昨收无效")
    if bc and price and abs(price / bc - 1) > MAX_PX_SKEW:
        st["why"].append("现价 %s 与最后K线收盘 %s 对不上" % (_px(price), _px(bc)))
    if pre and price and pre > 0:
        st["day_pct"] = (price / pre - 1) * 100.0
        if abs(st["day_pct"]) > MAX_ABS_DAY_PCT:
            st["why"].append("涨跌幅 %.2f%% 超出交易所极限，数据必错" % st["day_pct"])
    st["ok"] = not st["why"]
    return st


def revert_gate(res: dict, st: dict = None) -> dict:
    """反T卖出硬闸。返回 {allowed, blocked, phase, head, reason, do, wait_px, stats}。

    🚨 fail-closed：默认 allowed=False。只有把五道锁全部走完、且每道都留下证据，才置 True。
       任何异常、任何缺数据、任何对不上的数字，都停在「不许减」这一侧。

    phase:
      data_unreliable 行情不可信（不是今天 / 取不到 / 价格对不上）→ 什么都不许做
      open            开盘不足 40 分钟 → 5 分钟形态没成形，一律不判动作
      underwater      现价低于昨收       → 今天没涨，水下减＝卖在地板
      below_vwap      现价低于当日均价   → 只是低开修复，不是真反抽
      weak_rebound    距当日最低反弹不足 2% → 空间还不够一轮
    """
    st = st if isinstance(st, dict) else _session_stats(res)
    g = {"allowed": False, "blocked": True, "phase": "", "head": "", "reason": "",
         "do": "", "wait_px": None, "stats": st}

    # ---- 锁① 数据可信：拿不出证据，就不许减 ----
    if not st.get("ok"):
        why = "；".join(st.get("why") or ["行情不完整"])
        g.update(phase="data_unreliable",
                 head="⛔ 现在不给减仓提示：行情数据不可信",
                 reason=("这只票的行情这次没取全（<b>%s</b>），"
                         "系统<b>不会拿不完整的数据给你指方向</b>——那种提示比不给还危险。" % why),
                 do=("先点「🔄 刷新监测」重取一次行情；还是这样就说明行情源在抽风，"
                     "<b>今天这只票不要按系统动作操作</b>，等数据恢复。"))
        _safety_log("GATE_DATA", "%s %s" % (res.get("code") or "?", why))
        return g

    price = st.get("price")
    hm = st.get("hm") or ""
    pre, vw, low = st.get("pre_close"), st.get("vwap"), st.get("low")
    pct = st.get("day_pct")
    bars = int(st.get("bars") or 0)

    def _wait():
        cand = [x for x in (pre, vw) if x]
        return round(max(cand), 2) if cand else round(price, 2)

    # ---- 锁② 开盘不足 40 分钟：形态没成形 ----
    if "09:30" <= hm < SESSION_OPEN_END or bars < MIN_BARS:
        w = _wait()
        g.update(phase="open",
                 head="⏳ 现在不动手：开盘才 %s，5 分钟形态还没成形" % hm,
                 reason=("现在 <b>%s</b>，今天 5 分钟K线才走了 <b>%d</b> 根（现价 %s / 昨收 %s）。"
                         "背离、量能、均价都还没站住，这时候判出来的买卖点，"
                         "基本是开盘那几分钟的噪声——<b>不是盘面给出的信号</b>。"
                         % (hm, bars, _px(price), _px(pre))),
                 do=("等 <b>10:00 以后</b>再看动作。今天真要减，也得等它反抽到 "
                     "<b>%s</b> 上方站住再动手。" % _px(w)),
                 wait_px=w)
        return g

    EPS = 1e-6

    # ---- 锁③ 还在水下：今天压根没涨 ----
    if pre and price < pre - EPS:
        w = _wait()
        g.update(phase="underwater",
                 head="⏳ 现在不是减仓时点：还在水下（%s < 昨收 %s）" % (_px(price), _px(pre)),
                 reason=("现价 <b>%s</b> 低于昨收 <b>%s</b>（<b>%+.2f%%</b>），今天根本没涨起来。"
                         "反T第一步是<b>在反弹里减</b>——水下减＝把筹码卖在地板上，"
                         "后面一拉就是<b>卖飞</b>，比不做还糟。"
                         % (_px(price), _px(pre), pct or 0)),
                 do=("等它反抽到 <b>%s</b> 上方、<b>站住不回落</b>，再减 <b>1/3～1/2</b>；"
                     "始终站不上去就<b>不动</b>。" % _px(w)),
                 wait_px=w)
        return g

    # ---- 锁④ 翻红了但还在当日均价下方：低开修复，不算反抽 ----
    if vw and price < vw - EPS:
        g.update(phase="below_vwap",
                 head="⏳ 反抽还没站住：现价 %s 在今日均价 %s 下方" % (_px(price), _px(vw)),
                 reason=("现价 <b>%s</b> 虽然翻红了，但还在<b>今日均价 %s</b> 下方——"
                         "买的平均成本都在你上面，说明这波只是低开后的修复，不是真反抽。"
                         % (_px(price), _px(vw))),
                 do=("等站上均价 <b>%s</b>、回踩不破，再减 <b>1/3～1/2</b>。" % _px(vw)),
                 wait_px=round(max(vw, pre or vw), 2))
        return g

    # ---- 锁⑤ 距当日最低反弹太浅：不够一轮价差 ----
    if low and price and (price / low - 1) * 100 < MIN_REBOUND_PCT - EPS:
        w = round(low * (1 + MIN_REBOUND_PCT / 100.0), 2)
        g.update(phase="weak_rebound",
                 head="⏳ 反抽幅度太浅：离今日最低只 %+.2f%%" % ((price / low - 1) * 100),
                 reason=("今日最低 <b>%s</b>、现价 <b>%s</b>，只反弹 <b>%+.2f%%</b>——"
                         "这点空间连一轮价差都不够，减了也接不回便宜的，白贴手续费。"
                         % (_px(low), _px(price), (price / low - 1) * 100)),
                 do=("等反弹到 <b>%s</b> 以上再看减仓；不到就<b>不动</b>。" % _px(w)),
                 wait_px=w)
        return g

    # 五道锁全过：这才允许喊减
    g.update(allowed=True, blocked=False)
    return g


def _assert_no_sell(ts: dict, ctx: str = "") -> list:
    """硬不变量：没过闸门，就绝不允许任何卖出信号处于 active。兜底再剥一遍并记安全日志。"""
    if not isinstance(ts, dict):
        return []
    bad = [k for k in SELL_KEYS if (ts.get(k) or {}).get("active")]
    for k in bad:
        ts[k]["active"] = False
        ts[k]["gated"] = True
    if bad:
        _safety_log("INVARIANT", "%s 仍有卖出信号 active: %s —— 已强制剥离" % (ctx, bad))
    return bad


def apply_revert_gate(ts: dict, res: dict, st: dict = None) -> dict:
    """把闸门结果写进信号表：没过闸，卖出信号连 active 都不会有（不进轨迹/不进推送/不出卡）。

    这里不判断「本来有没有卖点」——**一律先看一眼闸门**。
    没卖点的票不会被贴上「现在不卖」，因为下面只在真的剥掉了 active 时才记 gate。
    """
    g = revert_gate(res, st)
    if not isinstance(ts, dict):
        return g
    if g.get("allowed"):
        ts["gate"] = g
        return g

    stripped = []
    keys = list(SELL_KEYS) + (["fan_buy"] if g.get("phase") in ("open", "data_unreliable") else [])
    for k in keys:
        v = ts.get(k)
        if isinstance(v, dict) and v.get("active"):
            v["active"] = False
            v["gated"] = True
            stripped.append(k)

    if stripped:
        ts["gate"] = g
        ts["priority"] = g["head"]
        if stripped != ["fan_buy"]:
            _safety_log("GATE_BLOCK", "%s phase=%s 拦下 %s（现价 %s / 昨收 %s）"
                        % (res.get("code") or "?", g.get("phase"), ",".join(stripped),
                           _px((g.get("stats") or {}).get("price")),
                           _px((g.get("stats") or {}).get("pre_close"))))
    # 最后一道兜底：不管上面逻辑怎么变，active 的卖出信号一律清掉
    _assert_no_sell(ts, ctx="apply_revert_gate(%s)" % (res.get("code") or "?"))
    return g


def sell_block_reason(s: dict) -> str:
    """独立复核（给推送端 / 读库端用）：只看摘要里已存的实况字段，不重新拉行情。

    返回空串 = 放行；非空 = 拦截原因。**字段缺失一律拦截**，绝不放行。
    """
    if not isinstance(s, dict):
        return "摘要缺失"
    try:
        price = float(s.get("price"))
        pre = float(s.get("prev_close") or 0)
        bars = int(s.get("day_bars") or 0)
        low = float(s.get("day_low") or 0)
        vw = float(s.get("vwap") or 0)
    except (TypeError, ValueError):
        return "摘要里没有实况字段"
    today = time.strftime("%Y-%m-%d")
    if str(s.get("bar_date") or "") != today:
        return "K线不是今天的（%s）" % (s.get("bar_date") or "无")
    if bars < MIN_BARS:
        return "开盘不足 %d 根5分钟" % MIN_BARS
    if not pre or not price:
        return "昨收/现价缺失"
    if price < pre - 1e-6:
        return "还在水下（%s < 昨收 %s）" % (_px(price), _px(pre))
    if vw and price < vw - 1e-6:
        return "在当日均价 %s 下方" % _px(vw)
    if low and (price / low - 1) * 100 < MIN_REBOUND_PCT - 1e-6:
        return "距当日最低只反弹 %.2f%%" % ((price / low - 1) * 100)
    return ""


def summarize(res: dict, risk: str = "standard", cost: float = None) -> dict:
    """把完整分析结果压成池子用的摘要（字段与详情页同源，数值完全一致）。
    risk = 学员风险档（只调日内暴跌灵敏度/量比/价差）；cost = 该学员给这只票填的持仓成本（只算浮亏幅度）。
    跨学员同代码只分析一次行情，但信号必须按各人自己的 risk/cost 在这里重算。"""
    from engine import data_fetch as dt
    from engine.signal_engine import build_t_signals
    dl = res["daily"]
    s = {
        "src": dt.data_source(),
        "code": res["code"], "name": res["name"],
        "score": res["score"], "level": res["level"], "action": res["action"],
        "last_time": res["last_time"],
        "price": dl["close"], "ma5": dl["ma5"],
        "premise_ok": dl["premise_ok"], "premise_desc": dl["desc"],
        "m5_macd": res["m5"]["macd_chain"], "m5_kdj": res["m5"]["kdj_chain"],
        "gc15_kdj": res["m15"]["gc_kdj"], "gc15_macd": res["m15"]["gc_macd"],
        "ma20_ok": res["ma20_5m"]["ok"], "ma20": res["ma20_5m"]["ma20_now"],
        "vol_ratio": res["volume"]["ratio"], "vol_ok": res["volume"]["ok"],
        "div_count": res["daily_div"],
    }
    strongest = max(s["m5_macd"], s["m5_kdj"])
    # hit 与详情页 A 级判定完全同一条规则，保证「池子说满足、点进去也是A级」
    s["hit"] = bool(dl["premise_ok"] and strongest >= 2
                    and (s["gc15_kdj"] or s["gc15_macd"]) and res["score"] >= 70)
    s["near"] = bool(not s["hit"] and dl["premise_ok"]
                     and (strongest >= 1 or res["score"] >= 55))
    # 三关进度（与详情页「过几关」口径一致）：前提没过时后两关不计，显示 0/3
    g2 = strongest >= 2
    g3 = bool(s["gc15_kdj"] or s["gc15_macd"])
    s["gates"] = {"g1": bool(dl["premise_ok"]), "g2": g2, "g3": g3,
                  "passed": (int(dl["premise_ok"]) + int(g2) + int(g3))
                            if dl["premise_ok"] else 0}
    # 做T四类 + 技术离场 —— 按该学员自己的风险档与成本价重算
    # 🚨 2026-11-09 用户拍板：**取消「止损线 / 止损幅度」这一整套口径**。
    #   理由原话：「学员亏损的幅度可以理解，但没必要再加什么止损幅度，这个太容易混淆了，
    #   只需要了解学员的平均持仓成本即可。」
    #   所以：不再有「成本 −5%/8%/12% 就触发」的线，不再有心理线与个股止损价两条线，
    #   也不再因为「到线了」催减仓。引擎内部仍会算出 cost_stop，这里直接丢弃不用；
    #   系统只保留客观事实（浮亏百分比、趋势、技术信号），动作一律由趋势 + 信号决定。
    ts_all = build_t_signals(res, risk, cost) if risk else dict(res.get("t_signals") or {})
    # 2026-11-09 起系统只做反T：优先级与 rule 原文一律走本文件的呈现层文案，
    # 不用引擎原文（引擎里有「正T T出 / 低吸加仓部分」这类句子，学员会以为要先去买）。
    # 2026-11-11 起 reasons 也一并换词 —— priority / rule / reasons 全走 clean_tsig，
    # 与详情页（server.py）共用同一个函数，避免「池子说反T、点进去写正T」。
    ts_all = clean_tsig(ts_all)
    s["t_signals"] = ts_all
    # ---- 反T卖出硬闸（fail-closed）：先减必须发生在反弹里 ----
    # 五道锁：数据可信 / 开盘40分钟 / 水上 / 站上均价 / 反抽≥2%。任一不过 → 卖出信号连 active 都没有。
    # 同时把「今日实况」一起存进摘要：推送端和读库端可以拿这几个字段独立复核一遍，
    # 不需要再信任一次算好的 active —— 多一层独立证据，少一次"数据断了就放行"的机会。
    _st = _session_stats(res)
    if isinstance(ts_all, dict):
        _g = apply_revert_gate(ts_all, res, _st)
        if _g.get("blocked") and _g.get("phase") in ("open", "data_unreliable"):
            s["hit"] = False        # 开盘噪声期 / 数据不可信时不报「三关全过」
            s["near"] = False
    s["prev_close"] = _st.get("pre_close")
    s["vwap"] = _st.get("vwap")
    # ---- 跌停价（呈现层专用：只供卡片文案与事实复核，不参与任何信号/闸门判定）----
    # 2026-11-16 兴森科技跌停日暴露：水下闸门的通用「等昨收 27.00」文案套在跌停票上，
    # 读起来就是「跌停了还等涨 11% 再减」——跌停日必须有专属话术，先要有跌停价可算。
    try:
        _pc = float(s.get("prev_close") or 0)
        _cd = str(res.get("code") or "")
        if _pc > 0:
            # 创业板 300/301、科创板 688/689 ±20%；其余主板/ETF ±10%（池内无 ST）
            _lbpct = 0.20 if _cd.startswith(("300", "301", "688", "689")) else 0.10
            s["limit_dn_px"] = round(_pc * (1 - _lbpct), 2)
    except (TypeError, ValueError):
        pass
    s["day_low"] = _st.get("low")
    s["day_bars"] = _st.get("bars")
    s["bar_date"] = _st.get("bar_date")
    s["data_ok"] = bool(_st.get("ok"))
    s["sell_guard"] = sell_block_reason(s) if isinstance(ts_all, dict) else ""
    if s["sell_guard"]:
        _assert_no_sell(ts_all, ctx="summarize(%s)" % (res.get("code") or "?"))
    # 持仓浮亏：只报「亏了多少」这个客观幅度，不设任何触发线
    try:
        _c = float(cost) if cost not in (None, "", 0, "0") else None
        _px = float(dl["close"])
        s["cost_pnl"] = round((_px - _c) / _c * 100, 2) if _c and _c > 0 and _px else None
        s["cost_px_gap"] = round(_px - _c, 2) if _c and _c > 0 and _px else None
    except (TypeError, ValueError):
        s["cost_pnl"], s["cost_px_gap"] = None, None

    # ---- 趋势定性所需的日线结构（呈现层用，不参与任何战法判据）----
    # 学员要的不是「到线就割」，而是「先看这只票现在是不是下跌通道，再决定怎么T」。
    # 只用日线已收出的数据算：日线 MA10/MA20、20日区间高低、MA5 是上翘还是下弯。
    _dt = dl.get("daily_tail")
    try:
        _cl = _dt["close"]
        _hi = _dt["high"] if "high" in _dt else _cl
        _lo = _dt["low"] if "low" in _dt else _cl
        _m5s = _dt["ma5"] if "ma5" in _dt else _cl.rolling(5, min_periods=2).mean()
        s["ma10"] = round(float(dl.get("ma10") or _cl.tail(10).mean()), 2)
        s["ma20d"] = round(float(_cl.tail(20).mean()), 2)          # 日线 MA20（区别于 5 分钟 ma20）
        s["hi20"] = round(float(_hi.tail(20).max()), 2)            # 20日区间上沿
        s["lo20"] = round(float(_lo.tail(20).min()), 2)            # 20日区间下沿
        s["ma5_prev"] = round(float(_m5s.iloc[-2]), 2)
        s["ma5_slope"] = round(float(_m5s.iloc[-1] - _m5s.iloc[-2]), 3)   # >0 上翘，<0 下弯
    except Exception:
        pass
    # ---- 主跌波段 0.5 反抽位（黄金分割口径，仅呈现层数据，不参与任何战法判据）----
    # 2026-11-16 回测（419 只活跃股 × 3114 段主跌波段）：反抽到主跌波段 0.5 位附近再减，
    # 接回率 89.5% / 卖飞率 64.2%，全面优于 +3% 基线（接回 5.8%）与 MA20（63.1%）。
    # 波段定义（从严，认不出就不给）：近 60 根日线里「先峰后谷」，峰→谷跌幅 ≥15%，
    # 0.5 位 = (峰 + 谷) / 2。数据不满足条件时字段缺省，卡片就不提 0.5 位（fail-closed）。
    try:
        _hv = [float(x) for x in (_dt["high"] if "high" in _dt else _cl).values]
        _lv = [float(x) for x in (_dt["low"] if "low" in _dt else _cl).values]
        _pk_i = max(range(len(_hv)), key=lambda i: _hv[i])
        if _pk_i < len(_lv) - 3:                      # 峰后至少还有 3 根，谷才有意义
            _tr_i = min(range(_pk_i + 1, len(_lv)), key=lambda i: _lv[i])
            _pk, _tr = _hv[_pk_i], _lv[_tr_i]
            if _pk > 0 and (_pk - _tr) / _pk >= 0.15:
                s["wave_hi"] = round(_pk, 2)
                s["wave_lo"] = round(_tr, 2)
                s["half_retrace"] = round((_pk + _tr) / 2.0, 2)
    except Exception:
        pass
    return s


def is_trading_day() -> bool:
    """用真实行情判断：上证指数 5 分钟线最后时间是否为今天（非交易日直接跳过扫描）"""
    try:
        from engine import data_fetch as dt
        df = dt.fetch_minute("999999", True, "5")
        last = str(df["time"].iloc[-1])[:10]
        return last[:10] == time.strftime("%Y-%m-%d")
    except Exception:
        return time.strftime("%w") not in ("0", "6")  # 兜底：工作日


# 【开关】JT_TIER=1 才启用；默认关闭时 scan() 行为与改造前逐字节一致。
TIER_ON = os.environ.get("JT_TIER", "0") == "1"
TIER_NEW_PER_ROUND = int(os.environ.get("JT_TIER_NEW", "120"))   # 每轮最多新入池票数
TIER_FILL_PER_ROUND = int(os.environ.get("JT_TIER_FILL", "200"))  # 每轮最多补摘要票数
TIER_MAX_UNKNOWN = int(os.environ.get("JT_TIER_UNKNOWN", "50"))  # 数据缺失时最多兜底几只
TIER_FAIL_RATIO = 0.30                                           # 失败率超此值 → 本轮退回全量

_tier_lock = threading.Lock()
_tier_pool = set()          # 上一轮在盯盘池里的代码（滞回用）
_tier_meta = {}             # code -> {"d3":..,"d4":..,"since":..,"sticky":bool}
_tier_stat = {"rounds": 0, "seen": 0, "picked": 0, "new": 0,
              "sticky": 0, "unknown": 0, "fallback": 0, "at": ""}


def _sticky_codes(uids_list) -> set:
    """有「未平减仓」的票：今天减过、还没接回。

    这类票必须继续盯。学员已经卖了一档、正在等接回价，如果因为它价格涨离
    支撑被踢出盯盘池，最该管的那只票就被静默丢掉了 —— 出池绝不等于停推。
    """
    out = set()
    for u in uids_list:
        try:
            for code, nodes in (tlog_today(u) or {}).items():
                if nodes and nodes[-1].get("action") == "SELL":
                    out.add(code)
        except Exception:            # noqa: BLE001
            continue
    return out


def tier_pick(jobs, uids_list=None, progress=None, force=None) -> list:
    """两级漏斗第一级：决定本轮哪些票值得真去拉 K 线。

    jobs 形如 [(code, name), ...]（已跨学员去重）。返回同结构子集。

    force：必须在本轮补一次完整分析的代码集合（今天还没有任何摘要的新票）。
        卡片不能空着——但也不必每轮都全量拉，所以给一个单独的、比新入池更宽的
        预算，几轮之内把摘要补齐即可（9:30-10:00 反T闸门本来就禁止减仓，
        这段时间把分数补齐不影响任何可执行动作）。

    任何异常都退回「全量扫描」——宁可多拉请求，也不能因为筛查故障漏掉信号。
    """
    from engine import pool_gate, quote_batch

    def log(msg):
        if progress:
            try:
                progress(msg)
            except Exception:        # noqa: BLE001
                pass

    if not jobs:
        return jobs
    try:
        codes = [c for c, _ in jobs]
        names = {c: n for c, n in jobs}
        quotes = quote_batch.fetch(codes)

        def _one(c):
            return c, pool_gate.quick(c, quote=quotes.get(c), name=names.get(c))

        gates = {}
        with ThreadPoolExecutor(max_workers=8) as ex:
            for c, g in ex.map(_one, codes):
                gates[c] = g

        bad = [c for c in codes if not (gates.get(c) or {}).get("ok")]
        if len(bad) > max(TIER_MAX_UNKNOWN, int(len(codes) * TIER_FAIL_RATIO)):
            log(f"⚠️ 入口筛查有 {len(bad)}/{len(codes)} 只拿不到日线/报价 → "
                f"本轮退回全量扫描（不冒险漏信号）")
            with _tier_lock:
                _tier_stat["fallback"] += 1
            return jobs

        sticky = _sticky_codes(uids_list or uids())
        with _tier_lock:
            was = set(_tier_pool)

        keep, unknown, newcomers = [], [], []
        for c in codes:
            g = gates.get(c) or {}
            if not g.get("ok"):
                unknown.append(c)
                continue
            if c in sticky:
                keep.append(c)
                continue
            if pool_gate.in_pool(g, c in was):
                (keep if c in was else newcomers).append(c)

        # 新入池限流：按「离支撑最近的优先」排队，超出的下一轮再进。
        # 开盘 9:30-9:35 可能上百只同时够格，一次全放会把请求打尖。
        newcomers.sort(key=lambda c: (gates[c].get("d3") is None,
                                      gates[c].get("d3") or 9))
        admitted = newcomers[:max(0, TIER_NEW_PER_ROUND)]

        # 补摘要：今天还没有任何摘要的票，单独给预算补一次完整分析，避免卡片空白。
        fill = [c for c in (force or ()) if c in gates and c not in keep
                and c not in admitted]
        fill = fill[:max(0, TIER_FILL_PER_ROUND)]

        picked = set(keep) | set(admitted) | set(fill) | set(unknown[:TIER_MAX_UNKNOWN])
        order = [c for c in codes if c in picked]

        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with _tier_lock:
            prev_meta = dict(_tier_meta)
            _tier_pool.clear()
            _tier_pool.update(picked)
            _tier_meta.clear()
            for c in codes:                      # 全部记录：没入池的也要说明原因
                g = gates.get(c) or {}
                _tier_meta[c] = {"d3": g.get("d3"), "d4": g.get("d4"),
                                 "result": g.get("result"),
                                 "in_pool": c in picked,
                                 "sticky": c in sticky,
                                 "fill": c in fill,
                                 "since": (prev_meta.get(c) or {}).get("since") or now}
            _tier_stat.update({
                "rounds": _tier_stat["rounds"] + 1, "seen": len(codes),
                "picked": len(picked), "new": len(admitted),
                "fill": len(fill),
                "sticky": len([c for c in picked if c in sticky]),
                "unknown": len(unknown[:TIER_MAX_UNKNOWN]), "at": now})

        log(f"入口筛查：{len(codes)} 只 → 盯盘池 {len(picked)} 只"
            f"（在池 {len(keep)} / 新入 {len(admitted)}"
            + (f" / 补摘要 {len(fill)}" if fill else "")
            + (f" / 未平减仓 {len([c for c in keep if c in sticky])}" if sticky else "")
            + (f" / 待入队 {len(newcomers) - len(admitted)}" if len(newcomers) > len(admitted) else "")
            + "）")
        return [(c, names.get(c)) for c in order]
    except Exception as e:           # noqa: BLE001
        log(f"⚠️ 入口筛查异常（{e!r}）→ 本轮退回全量扫描")
        with _tier_lock:
            _tier_stat["fallback"] += 1
        return jobs


def tier_meta() -> dict:
    """本轮每只票的入口判定（给页面显示「为什么没进盯盘池」）。"""
    with _tier_lock:
        return {c: dict(v) for c, v in _tier_meta.items()}


_GATE_REASON_CN = {
    "DENY_NO_BREAK5": "不在破五环境",
    "DENY_ILLIQUID": "成交额不足 5000 万",
    "DENY_LIMIT": "已到涨跌停",
    "DENY_DATA": "行情不足",
}


def _apply_tier_meta() -> int:
    """把「未入池」的结果写回各学员池，并**收掉屏外票遗留的动作提示**。

    两件事：
      ① it["gate"]：告诉页面这只票为什么没在盯盘池里（离支撑多远/哪一关没过），
         免得卡片只剩「暂无行情」。
      ② 🚨 屏外票上一轮算出来的「先减」绝不能再挂在页面上。
         学员只看页面就会照着做——这正是兴森科技那类事故的入口。
         这里复用 `_assert_no_sell` 把 active 的卖出信号强制剥掉（并记 safety.log），
         接回信号同理收掉。价格回到支撑附近后会自动重新入池、重新计算。

    只在状态真变化时写库，不制造无谓的整库落盘。
    """
    meta = tier_meta()
    if not meta:
        return 0
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    changed = stripped = 0
    with _lock:
        st = load_store()
        for _u, p in (st.get("users") or {}).items():
            for it in p.get("items") or []:
                m = meta.get(it["code"])
                if not m:
                    continue
                in_pool = bool(m.get("in_pool"))
                d3 = m.get("d3")
                new_gate = {"in_pool": in_pool, "result": m.get("result"),
                            "d3": round(d3 * 100, 1) if isinstance(d3, (int, float)) else None,
                            "at": now}
                old = it.get("gate") or {}
                if (old.get("in_pool") is not None and old.get("in_pool") == in_pool
                        and old.get("result") == new_gate["result"]
                        and old.get("d3") == new_gate["d3"]):
                    continue                       # 状态没变，不写
                it["gate"] = new_gate
                changed += 1
                if in_pool:
                    continue
                s = it.get("summary") or {}
                ts = s.get("t_signals")
                if not isinstance(ts, dict):
                    continue
                bad = _assert_no_sell(ts, ctx="tier_out(%s/%s)" % (_u, it["code"]))
                if (ts.get("fan_buy") or {}).get("active"):
                    ts["fan_buy"]["active"] = False
                    ts["fan_buy"]["gated"] = True
                    bad = bad + ["fan_buy"]
                if bad:
                    stripped += 1
                    _safety_log("TIER_OUT", "%s/%s 退出盯盘池，已收掉遗留动作 %s"
                                % (_u, it["code"], ",".join(bad)))
                    ts["gate"] = {
                        "allowed": False, "blocked": True, "phase": "tier_out",
                        "head": "⏸ 已退出盯盘池，暂时不给动作",
                        "reason": "它现在<b>%s</b>，不在做T射程内。"
                                  % (("离最近支撑还有 %.1f%%" % new_gate["d3"])
                                     if new_gate["d3"] is not None
                                     else _GATE_REASON_CN.get(new_gate["result"], "不满足做T条件")),
                        "do": "这一只先不用管；价格回到支撑附近会自动重新盯上。",
                        "wait_px": None, "stats": {},
                    }
                    ts["priority"] = ts["gate"]["head"]
        if changed:
            save_store(st)
    return changed


def _codes_without_summary(uids_list) -> set:
    """今天还没拿到任何摘要的票（新加的、或盘前刚加的）。

    不补这一次，卡片就会一直是「暂无行情」——省请求不能省到学员看不见东西。
    """
    out = set()
    with _lock:
        st = load_store()
        for u in uids_list or []:
            p = (st.get("users") or {}).get(clean_uid(u)) or {}
            for it in p.get("items") or []:
                if not (it.get("summary") or {}).get("price"):
                    out.add(it["code"])
    return out


def scan_tiered(uids_list=None, progress=None) -> dict:
    """两级漏斗版扫描：入口筛查 → 只对够格的票拉 K 线。其余逻辑与 scan() 完全一致。"""
    uids_ = [clean_uid(u) for u in uids_list] if uids_list is not None else uids()
    force = _codes_without_summary(uids_)
    r = scan(uids_list=uids_list, progress=progress,
             jobs_filter=lambda jobs: tier_pick(jobs, uids_list=uids_,
                                                progress=progress, force=force))
    _apply_tier_meta()
    return r


def tier_report() -> dict:
    """给 /api/ping、排障用的漏斗状态。"""
    with _tier_lock:
        return {"on": TIER_ON, "new_per_round": TIER_NEW_PER_ROUND,
                "pool_size": len(_tier_pool), "stat": dict(_tier_stat),
                "pool": sorted(_tier_pool)[:200]}

def scan(uids_list=None, codes_list=None, progress=None, jobs_filter=None) -> dict:
    """扫描学员池（缺省扫全部学员池）。

    关键设计：跨学员同代码只分析一次（行情去重），结果按归属写回各学员池。
    返回 {scanned, errors, total, src, at, hits, ups, per_user:{uid:{hits,ups,scanned,errors}}}

    jobs_filter：可选钩子，(jobs) -> jobs。用于两级漏斗在**去重之后、真正拉 K 线
    之前**做入口筛查（`scan_tiered` 用）。默认 None 时行为与改造前逐字节一致。
    """
    from engine.signal_engine import analyze

    def log(msg):
        if progress:
            try:
                progress(msg)
            except Exception:
                pass

    if uids_list is None:
        uids_list = uids()
    uids_list = [clean_uid(u) for u in uids_list]

    pools = {u: load(u) for u in uids_list}
    # 归集：code -> [uid, ...]；同一只票多人关注也只拉一次行情
    owners = {}
    for u, p in pools.items():
        for it in p["items"]:
            if codes_list is not None and it["code"] not in codes_list:
                continue
            owners.setdefault(it["code"], []).append(u)
    if codes_list is not None:
        for c in codes_list:
            if c not in owners:
                owners[c] = []
    if not owners:
        return {"scanned": 0, "hits": [], "ups": [], "errors": [],
                "per_user": {u: {"hits": [], "ups": [], "scanned": 0, "errors": []}
                             for u in uids_list}}

    jobs, seen = [], set()
    for u, p in pools.items():
        for it in p["items"]:
            if it["code"] in owners and it["code"] not in seen:
                seen.add(it["code"])
                jobs.append((it["code"], it.get("name")))
    for c in owners:
        if c not in seen:
            jobs.append((c, None))

    if jobs_filter is not None:
        before = len(jobs)
        jobs = jobs_filter(jobs)
        total = len(jobs)
        if (before - total) > 0:
            log(f"入口筛查：{before} 只 → 本轮真正拉 K 线 {total} 只（省掉 {before - total} 只）")
        if not jobs:
            log("入口筛查后本轮无标的进入盯盘池（不必担心：非不合格，只是没到条件）")
    else:
        total = len(jobs)

    log(f"开始扫描观察池：{len(uids_list)} 个学员池，去重后共 {total} 只标的…")

    results, errors = {}, {}
    done = {"n": 0}
    dlock = threading.Lock()
    # 🚨 数据源级熔断（2026-11-27）：腾讯惩罚盒升级后，扫描连发会给惩罚盒「续期」，
    #    越扫越封。连续 8 只取数失败（三域名均不可用/软禁）→ 提前收手：
    #    已成功的照常落库，没扫到的既不写错误也不动——学员保留上一轮好数据，
    #    由保鲜横幅提示时效；等探测通过再补扫。
    _src = {"n": 0, "down": False}

    def work(pair):
        code, name = pair
        if _src["down"]:
            return code, {"__skip__": True}
        try:
            res = analyze(code, name=name)
            with dlock:
                done["n"] += 1
                _src["n"] = 0                 # 成功一只就清零，熔断只看连续失败
                log(f"[{done['n']}/{total}] {code} {res['name']} 扫描完成 · "
                    f"{res['score']}分 {res['level']}级")
            return code, res
        except Exception as e:
            with dlock:
                done["n"] += 1
                log(f"[{done['n']}/{total}] {code} 扫描失败：{e}")
                if "三域名均不可用" in str(e) or "软禁" in str(e):
                    _src["n"] += 1
                    if _src["n"] >= 8 and not _src["down"]:
                        _src["down"] = True
                        log(f"⛔ 数据源连续 {_src['n']} 只失败（疑似惩罚盒），"
                            f"提前收手保住已成功的 {done['n'] - _src['n']} 只；"
                            f"未扫的保留上一轮数据，探测通过后自动补扫")
            return code, {"__error__": str(e)}

    # 2 线程并发：既缩短等待，又对数据源保持温和
    with ThreadPoolExecutor(max_workers=2) as ex:
        for code, r in ex.map(work, jobs):
            if "__skip__" in r:
                continue                      # 熔断放弃的：不写错误，保留上一轮数据
            if "__error__" in r:
                errors[code] = r["__error__"]
            else:
                results[code] = r

    # 写回各学员池 + 升级判定
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    today = time.strftime("%Y-%m-%d")
    per_user = {u: {"hits": [], "ups": [], "coststops": [], "stoploss": [],
                    "fansells": [], "fanbuys": [], "zhengsells": [],
                    "scanned": 0, "errors": []}
                for u in uids_list}
    all_hits, all_ups = [], []
    all_csl, all_sl, all_fs, all_fb, all_zs = [], [], [], [], []
    with _lock:
        st = load_store()
        for u, p in pools.items():
            p = st["users"].get(u)
            if p is None:
                continue
            for it in p.get("items", []):
                code = it["code"]
                if code in errors:
                    it["error"] = errors[code]
                    it["error_at"] = now
                    it["level_up"] = False      # 过期数据不得触发「升级提醒」
                    per_user[u]["errors"].append(code)
                    continue
                s = results.get(code)
                if s is None:
                    continue
                # 按该学员自己的【风险档 + 持仓成本】重算：同代码行情只拉一次，
                # 但持仓止损必须各算各的（A 学员成本 30 元、B 学员成本 20 元，结论不同）
                s = summarize(s, risk=prefs_get(u), cost=it.get("cost"))
                prev = it.get("level") or it.get("prev_level") or (it.get("summary") or {}).get("level")
                it["prev_level"] = prev
                it["summary"] = s
                it["summary_at"] = now          # 本次摘要（数据）生成时间，前端据此标注时效
                it["name"] = s["name"]
                it["scanned_at"] = now
                it["error"] = None
                it["error_at"] = None
                up = prev is not None and LEVEL_ORDER.get(s["level"], 0) > LEVEL_ORDER.get(prev, 0)
                it["level_up"] = bool(up)
                it["prev_level"] = s["level"] if prev is None else prev
                if s["hit"]:
                    per_user[u]["hits"].append(code)
                    all_hits.append(code)
                if up:
                    rec = {"code": code, "name": s["name"],
                           "from": prev, "to": s["level"]}
                    per_user[u]["ups"].append(rec)
                    all_ups.append(dict(rec, uid=u))
                # 做T信号 + 技术离场 归集（2026-11-09 起不再有「持仓止损」一档）
                ts = s.get("t_signals") or {}
                # 统计按「引擎判出多少」算，被反T闸门挡下的也计入（否则日志会误报「今天没卖点」）
                _on = lambda k: bool((ts.get(k) or {}).get("active") or (ts.get(k) or {}).get("gated"))
                if _on("stop_loss"):
                    per_user[u]["stoploss"].append(code); all_sl.append(code)
                if _on("fan_sell"):
                    per_user[u]["fansells"].append(code); all_fs.append(code)
                if ts.get("fan_buy", {}).get("active"):
                    per_user[u]["fanbuys"].append(code); all_fb.append(code)
                if _on("zheng_sell"):
                    per_user[u]["zhengsells"].append(code); all_zs.append(code)
                # 当日信号轨迹：一个时间点只记「一个动作」（卖 / 买）。
                # 按优先级取唯一主导信号决定方向；其余同向命中只作为判断依据，
                # 反方向信号本轮让路不记 —— 轨迹只保留客观动作节点，不配成一轮T。
                _active = [k for k in SIGNAL_PRIO
                           if (k != "hit" and (ts.get(k) or {}).get("active"))
                           or (k == "hit" and s.get("hit"))]
                if _active:
                    _dom = _active[0]
                    _act = ACTION_OF[_dom]
                    _ev = [k for k in _active if ACTION_OF[k] == _act]
                    _tlog_action_nolock(st, u, code, _act, _dom, _ev,
                                        price=s.get("price"),
                                        kline_time=s.get("last_time"))
            p["last_scan"] = now
            p["last_scan_date"] = today
            p["data_src"] = (results and next(iter(results.values())).get("src")) \
                or p.get("data_src", "")
            per_user[u]["scanned"] = len([c for c in owners if c in results and any(
                it["code"] == c for it in p.get("items", []))])
        save_store(st)

    # 🚨 扫完立刻自查一遍：库里只要出现「挂着卖点、却过不了减仓前检查」的条目，
    #    就地剥掉 + 写 safety.log。这样每一轮扫描（含盘中每 120s 的监测）都自带体检，
    #    不依赖任何人记得去跑 audit ——「不能再次出现」靠的是这个，不是靠记性。
    _bad = 0
    for _u, _p in (st.get("users") or {}).items():
        for _it in (_p.get("items") or []):
            _s = _it.get("summary") or {}
            _ts = _s.get("t_signals") if isinstance(_s, dict) else None
            if not isinstance(_ts, dict):
                continue
            if any((_ts.get(k) or {}).get("active") for k in SELL_KEYS) and sell_block_reason(_s):
                _stripped = _assert_no_sell(_ts, ctx="post-scan(%s)" % _it.get("code"))
                if _stripped:
                    _bad += 1
                    _safety_log("POST_SCAN", "%s/%s 扫完发现非法卖点 %s（%s）→ 已剥掉"
                                % (_u, _it.get("code"), ",".join(_stripped),
                                   sell_block_reason(_s)))
                    _ts["gate"] = {
                        "allowed": False, "blocked": True, "phase": "post_scan",
                        "head": "⏳ 现在不是减仓时点（扫描后复核未通过）",
                        "reason": "这一轮算出来的卖点过不了减仓前检查：<b>%s</b>。"
                                  % sell_block_reason(_s),
                        "do": "先不动手；下一次刷新后按最新数据再看。", "wait_px": None,
                        "stats": {},
                    }
                    _ts["priority"] = _ts["gate"]["head"]
    if _bad:
        save_store(st)

    log(f"扫描完成：{len(results)} 只成功，{len(errors)} 只失败；"
        f"已满足做T条件 {len(all_hits)} 条（按学员归属计），等级提升 {len(all_ups)} 条")
    if _bad:
        log(f"🚨 扫描后自查发现 {_bad} 条非法卖点，已就地剥离（详见 safety.log）")
    return {"scanned": len(results), "errors": list(errors.keys()),
            "hits": all_hits, "ups": all_ups,
            "coststops": all_csl, "stoploss": all_sl,
            "fansells": all_fs, "fanbuys": all_fb, "zhengsells": all_zs,
            "total": total,
            "src": (results and next(iter(results.values())).get("src")) or "",
            "at": now, "per_user": per_user}


def _in_session() -> bool:
    """是否处于 A 股交易时段（含集合竞价与尾盘），用于判断盘中数据是否已过期"""
    lt = time.localtime()
    if lt.tm_wday >= 5:
        return False
    hm = lt.tm_hour * 60 + lt.tm_min
    return (9 * 60 + 25) <= hm <= (11 * 60 + 32) or (13 * 60) <= hm <= (15 * 60 + 3)


def trend_of(it: dict) -> dict:
    """个股「当下趋势」定性（呈现层，只做客观描述，不产生任何买卖信号）。

    学员的原话：先判断这只票当下的趋势适不适合做T——下跌通道里就是先卖、后面再
    找机会买回来；不是下跌通道，那就是另一种说法。所以被套时必须先回答「现在是什么趋势」。

    用日线已收出的数据判（不改任何战法判据）：
      空头排列 ma5<ma10<ma20 且价在 ma5 下方  → 下跌通道
      价站上 ma5、ma5 上翘                     → 反弹修复中 / 上升趋势
      三条均线纠缠、价在 20 日区间内            → 横盘震荡
    返回 {key,label,tone,why,px}
      key: down | range | up | unknown
    """
    def num(v):
        try:
            return float(v)
        except Exception:
            return None

    price, ma5 = num(it.get("price")), num(it.get("ma5"))
    ma10, ma20 = num(it.get("ma10")), num(it.get("ma20d"))
    slope = num(it.get("ma5_slope"))
    hi20, lo20 = num(it.get("hi20")), num(it.get("lo20"))
    px = {"price": price, "ma5": ma5, "ma10": ma10, "ma20": ma20,
          "hi20": hi20, "lo20": lo20}

    def f2(v):
        try:
            return f"{float(v):.2f}"
        except Exception:
            return "—"

    if price is None or ma5 is None:
        return {"key": "unknown", "label": "趋势待确认", "tone": "unknown",
                "why": "均线还没取到，先刷新一次再看。", "px": px}

    # 数据不足时只按破五粗判，宁可说清「数据不足」也不硬编一个结论
    if ma10 is None or ma20 is None:
        if price < ma5:
            return {"key": "down", "label": "弱势下行", "tone": "danger",
                    "why": f"现价 {f2(price)} 在 MA5（{f2(ma5)}）下方，均线数据不足只做粗判。",
                    "px": px}
        return {"key": "up", "label": "反弹修复中", "tone": "ok",
                "why": f"现价 {f2(price)} 站上 MA5（{f2(ma5)}），均线数据不足只做粗判。",
                "px": px}

    bear = ma5 < ma10 and ma10 < ma20           # 空头排列
    # 短均线明显低于中均线（差 0.5% 以上）才算「真的空头」，避免均线贴在一起的假信号
    bear_sep = ma5 < ma10 * 0.995 and ma10 < ma20
    bull = ma5 > ma10 > ma20                    # 多头排列
    below5 = price < ma5
    tight = (max(ma5, ma10, ma20) - min(ma5, ma10, ma20)) / max(1e-9, price) <= 0.035

    if bear and below5:
        return {"key": "down", "label": "下跌通道", "tone": "danger",
                "why": (f"现价 {f2(price)} 压在 MA5（{f2(ma5)}）下方，"
                        f"MA5 {f2(ma5)} / MA10 {f2(ma10)} / MA20 {f2(ma20)} 依次向下，"
                        f"是空头排列。"),
                "px": px}
    if below5 and ma5 < ma10:
        return {"key": "down", "label": "下跌通道（短均线走坏）", "tone": "danger",
                "why": (f"现价 {f2(price)} 在 MA5（{f2(ma5)}）下方，且 MA5 已跌破 MA10（{f2(ma10)}），"
                        f"短期趋势向下。"),
                "px": px}
    # 「短期真的转强」的确认条件：MA5 必须已经上翘，并且（站上 MA10 或高出 MA5 2% 以上）。
    # 只站上 MA5 一点点、MA5 刚走平，还不足以说「修复中」——那仍然是下跌通道里的反抽。
    _gap5pct = (price / ma5 - 1) if ma5 else 0.0
    _repair_ok = (slope is not None and slope >= 0) and (
        (ma10 is not None and price >= ma10) or _gap5pct >= 0.02)

    # 🔑 2026-11-11 用户质问兴森科技（002436）：现价 29.72 已连续 3 个交易日站在 MA5
    #    (27.51) 上方、高出 8.03%，MA5 由 27.17 上翘到 27.51、今天还放量（+7.72%）突破了
    #    MA10，系统却写「刚回到 MA5 上方」「弱势反抽（下跌通道里的反弹）」。
    #    根因：这条 `bear_sep and not below5` 排在「MA5 上翘 → 反弹修复中」**之前**，
    #    且完全不看 MA5 的方向 —— 只要 MA5<MA10（差 1.3% 也算），价格站多高都照样判「弱势反抽」。
    #    修法：只有「还没拿到修复证据」（_repair_ok=False）才算弱势反抽；
    #    MA5 已上翘且站上 MA10 / 明显离开 MA5 的，交给下面的修复分支。
    #    判据只影响「这张卡怎么描述」，不动任何买卖信号（仍由引擎决定）。
    if bear_sep and not below5 and not _repair_ok:
        gap5 = (price / ma5 - 1) * 100 if ma5 else 0.0
        _gap = f"（高出 {gap5:.1f}%）" if gap5 >= 1.0 else ""
        _decl = "还在往下弯" if (slope is None or slope < 0) else "刚走平"
        return {"key": "down", "label": "弱势反抽（下跌通道里的反弹）", "tone": "danger",
                "why": (f"现价 {f2(price)} 站上 MA5（{f2(ma5)}）{_gap}，但 MA5 {_decl}、"
                        f"MA5 {f2(ma5)} / MA10 {f2(ma10)} / MA20 {f2(ma20)} 仍是空头排列，"
                        f"这是下跌通道里的反弹，不是趋势转多。"),
                "px": px}
    if not below5 and bull:
        return {"key": "up", "label": "上升趋势", "tone": "ok",
                "why": (f"现价 {f2(price)} 站上 MA5（{f2(ma5)}），"
                        f"MA5 / MA10 / MA20 依次向上，是多头排列。"),
                "px": px}
    if not below5 and (slope is None or slope >= 0):
        # 2026-11-11 起这里会接到「MA5 已上翘」的票（以前被上面的弱势反抽分支提前吃掉）。
        # 若均线仍是空头排列，必须把「修复」和「反转」的区别讲清楚，不能让学员当成转多去追。
        gap5 = (price / ma5 - 1) * 100 if ma5 else 0.0
        _parts = [f"现价 {f2(price)} 已站上 MA5（{f2(ma5)}）上方 {gap5:.1f}%"]
        if ma10 and price >= ma10:
            _parts.append(f"并站上 MA10（{f2(ma10)}）")
        _why = "，".join(_parts) + "，"
        _why += (f"MA5 正在上翘（{slope:+.2f}）" if slope is not None
                 else "短期均线走平")
        if bear_sep and ma20:
            _why += (f"；但 MA20（{f2(ma20)}）还压在头上、均线尚未排成多头，"
                     f"按修复中的反弹看，不当反转——反弹里先减、回落再接，别当趋势去追。")
        else:
            _why += "。"
        return {"key": "up", "label": "反弹修复中", "tone": "ok", "why": _why, "px": px}
    if tight:
        rng = f"{f2(lo20)}~{f2(hi20)}" if (lo20 and hi20) else "近期区间"
        return {"key": "range", "label": "横盘震荡", "tone": "warn",
                "why": (f"现价 {f2(price)} 在 {rng} 区间内来回，"
                        f"MA5/10/20（{f2(ma5)}/{f2(ma10)}/{f2(ma20)}）粘在一起，没有明确方向。"),
                "px": px}
    if below5:
        return {"key": "down", "label": "弱势下行", "tone": "danger",
                "why": (f"现价 {f2(price)} 在 MA5（{f2(ma5)}）下方，"
                        f"MA10 {f2(ma10)}、MA20 {f2(ma20)} 还没完全走坏，但重心在下移。"),
                "px": px}
    # 2026-11-11：最后这条兜底的文案原来写死「在 MA5 附近来回」，
    #   但科翔股份（300903）现价 76.48、MA5 73.18 差 4.5%，仍被说成「在 MA5 附近」。
    #   改成按实际距离描述，别把位置说错。
    _d5 = (price / ma5 - 1) * 100 if ma5 else 0.0
    return {"key": "range", "label": "震荡整理", "tone": "warn",
            "why": (f"现价 {f2(price)} 在 MA5（{f2(ma5)}）"
                    f"{'上方' if _d5 >= 0 else '下方'} {abs(_d5):.1f}%，"
                    f"MA5 方向不明、均线相互交叉，短期没有明确趋势。"),
            "px": px}


# （2026-11-09 用户拍板后不再计算「个股止损价」：止损线整套口径取消，
#   系统只保留「持仓成本 → 浮亏幅度」这一条客观事实，不再自造任何止损位）


def situation_guide(it: dict, tlog: list = None) -> dict:
    """按「这只票在你手上的处境」给一份能照着做的操作方案（页面/推送共用，唯一真源）。

    🚨 2026-11-09 用户拍板：**系统只做反T（先卖后接），不做正T**。
       原话：「学员现在大多数都是重仓被套，被套的个股偶有反弹，但趋势还是比较弱，
       且学员手里也没多少剩余资金了，这个时候适合做反T。」
       反T = 先用底仓在反弹里卖掉一部分 → 回落有价差再接回同等数量，
       不新增资金，用盘中那一波反弹摊薄成本。

    所以呈现层只给两个动作：
       ① 先减（反T第一步）：破位 / 反抽到末端 / 反弹到位 → 减一档底仓，腾出钱
       ② 接回（反T第二步）：现价明显低于减仓价 + 破五修复 + 放量 → 接回同等数量
    不再出现「低吸建仓 / 先买后卖 / T出加仓部分」这类正T语句。

    定位仍是呈现层：不改任何战法判据（信号触发条件、三关、风险档、优先级一律不动），
    也不替学员宣布「今天做成了一轮反T」；但必须明确回答「我现在该做什么」。

    返回 {pos:{tag,tone,text}, trend:{...}, act:{head,tone,items:[...]},
          watch:[...], spread:..|None, stop:None, pnl}
    """
    price, cost, pnl = it.get("price"), it.get("cost"), it.get("cost_pnl")
    # 两个页面同一套反T逻辑：解套页填成本（能算浮亏）｜做T页不填成本（只看价差）
    mode = str(it.get("mode") or "jietuo")
    profit = (mode == "profit")
    ma5, vol_ok = it.get("ma5"), it.get("vol_ok")
    premise_ok = it.get("premise_ok")
    # 趋势卡也过一道闸门：结论与文案若和真实均线打架，直接换成中性事实句
    tr = factguard.guard_trend(trend_of(it), it)
    tpx = tr.get("px") or {}
    hi20, lo20 = tpx.get("hi20"), tpx.get("lo20")
    ma10, ma20 = tpx.get("ma10"), tpx.get("ma20")
    nodes = norm_tlog(tlog if tlog is not None else (it.get("tlog") or []))
    sell = next((x for x in nodes if x["action"] == "SELL"), None)

    def f2(v):
        try:
            return f"{float(v):.2f}"
        except Exception:
            return "—"

    def num(v):
        try:
            return float(v)
        except Exception:
            return None

    # 🚨 不再有任何止损线（既没有心理止损值，也没有个股止损价）。
    #   学员只填一个平均持仓成本，系统据此算「亏了多少」这个客观幅度；
    #   动作只看趋势与技术信号——反T本身就是「不止损、靠来回做差价摊成本」。

    # ---------- ① 你的处境：亏了多少（只报客观幅度，不给线） ----------
    if num(price) is None:
        pos = {"tag": "暂无行情", "tone": "unknown",
               "text": "这只票还没取到实时行情，下面的建议不能当依据，先刷新一次。"}
    elif num(cost) is None or pnl is None:
        if profit:
            pos = {"tag": "做T页 · 不填成本", "tone": "ok",
                   "text": (f"现价 <b>{f2(price)}</b>。这一页不填持仓成本，所以不显示你亏多少；"
                            f"动作和解套页是同一套——<b>只做反T：反弹里先减一档，回落有价差再接回</b>，"
                            f"不新增资金。")}
        else:
            pos = {"tag": "未填持仓成本", "tone": "unknown",
                   "text": (f"你还没填<b>持仓成本</b>——系统算不出这只票你亏多少，也给不了解套方案，"
                            f"只能看技术信号。现价 <b>{f2(price)}</b>，把<b>加权均价</b>填一次"
                            f"（卡片上「💰 持仓成本」，券商App「成本价」那栏直接抄就行），"
                            f"之后每只票都会告诉你亏了多少、现在该怎么做。")}
    else:
        p = num(pnl) or 0.0
        # 标签只描述「套得多深」，不含任何线、不暗示触发
        if p <= -20:
            tag, tone = "深度套牢", "danger"
        elif p <= -10:
            tag, tone = "套得较深", "danger"
        elif p <= -3:
            tag, tone = "浅套", "warn"
        elif p < 0:
            tag, tone = "微亏", "warn"
        elif p < 3:
            tag, tone = "成本附近", "ok"
        else:
            tag, tone = "浮盈", "ok"
        txt = (f"你持仓成本 <b>{f2(cost)}</b>，现价 <b>{f2(price)}</b>，"
               f"浮动盈亏 <b>{p:+.2f}%</b>")
        gap = num(it.get("cost_px_gap"))
        if gap is not None:
            txt += (f"（每股{'亏' if gap < 0 else '赚'} <b>{abs(gap):.2f}</b> 元）")
        pos = {"tag": tag, "tone": tone, "text": txt + "。"}

    # ---------- ② 今天提示过减仓没有：反T的「卖」那一腿，用来算价差 ----------
    spread = None
    sp, nw = num(sell.get("price")) if sell else None, num(price)
    if sp and nw:
        spread = {"t": sell["t"], "sell": sp, "now": nw,
                  "pct": (nw - sp) / sp * 100.0}

    items, watch, head, tone2 = [], [], "", "info"
    pnl_v = num(pnl)
    held = pnl_v is not None and pnl_v < 0
    tk = tr.get("key")

    # ---------- ③ 现在该做什么 ----------
    # 必须按「此刻是否仍有信号成立」判，不能拿当日轨迹的最后一个节点当「现在」。
    ts_now = it.get("t_signals") or {}
    cur_kind = ""
    for _k in ("stop_loss", "fan_sell", "zheng_sell", "fan_buy"):
        if (ts_now.get(_k) or {}).get("active"):
            cur_kind = _k
            break
    if not cur_kind and it.get("hit"):
        cur_kind = "hit"
    faded = ""
    if not cur_kind and nodes:
        _f = nodes[-1]
        faded = (f"今天 {_f['t']} 提示过{_f['label'].split(' ', 1)[-1]}，"
                 f"<b>但这个信号现在已经不再触发</b>——它是那个时点上成立的，随行情变化已经消失。"
                 f"所以下面按<b>当下</b>的趋势和位置给你动作。")

    def _trig(kd, n=2):
        return "、".join(((ts_now.get(kd) or {}).get("triggers") or [])[:n])

    def _back_items(sell_px=None):
        """接回条件：反T第二步，所有分支共用同一口径（MA5 + 价差）。"""
        out = []
        cond = (f"① 站回 MA5（{f2(ma5)}）上方 ② MA5 上翘 ③ 放量" if ma5
                else "① 站回 5 日线上方 ② MA5 上翘 ③ 放量")
        out.append(f"<b>什么时候接回</b>：{cond}——三条同时满足才接。")
        if sell_px and sell_px.get("sell"):
            s0 = float(sell_px["sell"])
            out.append(f"<b>还要有价差</b>：接回价要比 {sell_px.get('t') or '你'} 的减仓位 "
                       f"{f2(s0)} 低 <b>3% 以上</b>（低于 <b>{f2(s0 * 0.97)}</b>）；"
                       f"只低 1%~2% 扣掉双边手续费基本白做。")
        else:
            out.append("<b>还要有价差</b>：接回价要明显低于你这次减仓的价位（低 <b>3% 以上</b>），"
                       "否则不接——反T赚的就是这个差。")
        return out

    _gate = (it.get("t_signals") or {}).get("gate") or {}
    # 🔑 2026-11-09 晚·用户质问复旦张江（688505）：
    #    「并不是因为今天系统没有给卖点，所以今天不接。这和今天的状态就没有关系。
    #      如果我是今天首次添加，应该在技术面上判断，是不是应该先卖后买。」
    #    两条铁律：
    #    ① `reduced` = 今天真的减过一档（tlog 里有 SELL 节点）。没减过就没有「接回」这回事，
    #       买点成立也不叫接回，那叫加仓；此时只按**反T第一步（先减）**给判断。
    #    ② 减仓闸门（现在不卖）优先于任何买/接回分支——闸门在说话，就不能反过来说"该接回"。
    #       唯一例外：今天减过、且现在有接回信号 → 那是在评审"接不接"，闸门管的是"卖"，不冲突。
    reduced = bool(sell)
    _gates = it.get("gates") or {}
    _passed = _gates.get("passed")
    _gate_wins = bool(_gate.get("blocked")) and not (
        reduced and cur_kind in ("fan_buy", "hit"))
    if not cur_kind or _gate_wins:
        if _gate.get("blocked"):
            # 有卖出信号、但过不了「在反弹里减」这道闸：明说现在不卖、等到哪个价再卖。
            # 🚨 2026-11-09 兴森科技事故：09:35 价格 25.58 还在水下（昨收 25.65），
            #    系统却喊「反弹到位先减」，减仓位 25.90；当天最高 27.72。这就是卖飞。
            # 🔒 2026-11-09 晚·用户要求精简：原来 head + reason + 两条通用警告＝同一件事讲四遍
            #    （"水下"说两遍、"卖在地板上/卖飞"说两遍），学员看着累。
            #    现在只留「为什么现在不卖」（head 一句）+「到点怎么做」（do 一句）。
            #    reason 仍留在后端摘要里，供推送端与自查用，只是不再铺到学员面前。
            _h = (_gate.get("head") or "").replace("⏳ ", "").strip()
            # 首次加入时标题前面已有「反T第一步·现在先不动」，这里不再重复「现在不是减仓时点」
            if not reduced and _h.startswith("现在不是减仓时点"):
                _h = _h.split("：", 1)[1].strip() if "：" in _h else ""
            tone2 = "warn"
            if not reduced:
                # 首次加入 / 今天还没减：先回答「技术面该不该减」，再说位置不对。
                head = "反T第一步·现在先不动：" + (_h or "还没到减仓时点")
                if it.get("hit") or _passed == 3:
                    items.append("技术面<b>已经够减仓条件</b>（破五 + 5 分双背离 + 15 分金叉都成立）——"
                                 "不是不能减，是<b>现在这个位置不对</b>。")
                elif _passed is not None:
                    items.append("三关只过了 <b>%d/3</b>，本来就不该现在减。" % _passed)
            else:
                head = _h or "现在不是减仓时点"
            # head 本身就是卡片标题，items 里不再抄一遍（否则同一句话上下显示两次）
            if not head:
                items.append("现在不是减仓时点。")
            if _gate.get("do"):
                items.append("<b>现在怎么做</b>：" + _gate["do"])
            if not reduced:
                items.append("<b>减完这一档</b>：等它跌到减仓价下方 <b>3% 以上</b>、又站回 MA5 放量，"
                             "再<b>等量接回</b>——不新增资金。")
            _wp = num(_gate.get("wait_px"))
            if _wp:
                watch.append("盯 <b>%s</b>：站上去、回踩不破，才是可以动手的价。" % f2(_wp))
        else:
            if faded:
                items.append(faded)
            if tk == "down":
                head, tone2 = "下跌通道：等反抽再减，减完等跌稳接回（反T第一步，不是认亏）", "warn"
                items.append(f"{tr['label']}——{tr['why']}")
                # 🔑 2026-11-11 用户质问兴森科技：原来这句写死「等它反抽到 MA5 / 今日均价附近再减」。
                #    现价 29.72 比 MA5（27.51）高 8.03%，照这句话做等于要它先跌 7.4% 才减 ——
                #    反T是「反弹里先减」，反抽都已经走出来了，还在让人等反抽，方向说反了。
                #    现在按「现价离 MA5 多远」分开说：离开 3% 以上＝反抽已到，就地减；贴着才叫等反抽。
                _px, _m5 = num(price), num(ma5)
                _gap5 = (_px / _m5 - 1) if (_px and _m5) else None
                if _gap5 is not None and _gap5 >= 0.03:
                    head = "下跌通道里的反抽已经走出来了：就在这一档先减（反T第一步，不是认亏）"
                    items.append(
                        f"<b>动作</b>：<b>不是等反抽，反抽已经到了</b>——现价 {f2(_px)} 高出 MA5"
                        f"（{f2(_m5)}）<b>{_gap5*100:.1f}%</b>，就在<b>当前这一档减</b>："
                        f"重仓的减到 <b>一半以下</b>，仓位不重的先减 <b>1/3</b>。"
                        "这不是割肉离场，是<b>先卖后买</b>：腾出钱，等它跌稳了用更低的价格接回来，"
                        "股数不变、成本才降得下来。")
                else:
                    items.append("<b>动作</b>：<b>不要现在追着卖</b>——等它反抽到 MA5 / 今日均价附近再减："
                                 "重仓的减到 <b>一半以下</b>，仓位不重的先减 <b>1/3</b>。"
                                 "这不是割肉离场，是<b>先卖后买</b>：腾出钱，等它跌稳了用更低的价格接回来，"
                                 "股数不变、成本才降得下来。")
                items.append("<b>不抄底、不摊平</b>——通道没走完，越跌越买是把小亏拖成大亏。")
                items += _back_items({"t": "这次减仓", "sell": None})
                # 价格已在 MA5 上方 1% 以上时，「站不回去就一直空着」是一句自相矛盾的空话
                # （已经站上去了），改成「守住 MA5，跌回去才算修复失败」；
                # 只微幅贴着 MA5（<1%）时仍保留原文，那种位置随时会掉回去。
                if _m5 and _px and _px > _m5 * 1.01:
                    watch.append(f"守住 MA5 {f2(_m5)}：重新跌回它下方，才算这波反弹失败、回到下跌通道里。")
                else:
                    watch.append(f"盯 MA5 {f2(ma5)}：站不回去就一直空着，别中途抄底。" if ma5
                                 else "盯 5 日线：站不回去就一直空着，别中途抄底。")
                if lo20:
                    watch.append(f"跌破 20 日低点 {f2(lo20)} → 等反抽，不要在下跌里追加卖出。")
            elif tk == "range":
                head, tone2 = "横盘震荡：现在在中间别动，等到上沿再减、回到下沿再接", "info"
                items.append(f"{tr['label']}——{tr['why']}")
                if hi20 and lo20:
                    items.append(f"区间就在 <b>{f2(lo20)} ~ {f2(hi20)}</b>。横盘里的反T只有一件事："
                                 f"<b>上沿减、下沿接</b>，中间位置不做。")
                    items.append(f"现在 {f2(price)} 在中间：<b>既不用减、也先别接</b>，等它走到边沿。")
                    watch.append(f"到上沿 {f2(hi20)} 附近先减一档；回到下沿 {f2(lo20)} 附近再接回。")
                    watch.append(f"有效跌破下沿 {f2(lo20)} → 性质变了，按下跌通道处理，反抽再减。")
                else:
                    items.append("均线粘在一起、区间还没量出来：先别动，等它自己走到边沿。")
                    watch.append("等区间上下沿走出来再动手。")
            elif tk == "up":
                # 🔑 2026-11-11 兴森科技 002436：原来写死「等反弹到 MA10 附近减」，
                #    可现价 29.72 已经站上 MA10（27.88）6.6% —— 再让学员「等反弹到 MA10」
                #    等于等它跌回来。改成取「现价上方最近的那道阻力」，全都在下方就直说。
                _px = num(price)
                _tn = None
                _tg = [(n, v) for n, v in (("MA10", num(ma10)), ("MA20", num(ma20)),
                                           ("20 日高点", num(hi20)))
                       if v and _px and v > _px * 1.005]
                if _tg:
                    _tn, _tv = _tg[0]
                    pos_txt = f"<b>{_tn}（{f2(_tv)}）</b>"
                    head = f"趋势在修复：别在这里减，等反弹到 {_tn} 附近再减一档"
                    items.append(f"{tr['label']}——{tr['why']}")
                    items.append(f"修复途中不追、不在这里割。反弹到 {pos_txt}附近，"
                                 "减 <b>1/3～1/2</b>，等回落有价差再接回来。")
                    if len(_tg) > 1:
                        items.append(f"再往上就是 <b>{_tg[1][0]}（{f2(_tg[1][1])}）</b>"
                                     "——那里是第二档减仓位，不是加仓位。")
                else:
                    # 现价已经站在所有短中期均线和 20 日高点之上：上方没有可参照的阻力了
                    head = "趋势在修复：上方已无均线压制，越涨越减，不追高"
                    items.append(f"{tr['label']}——{tr['why']}")
                    items.append("修复途中不追、不在这里割。现价已在 MA10 / MA20 / 20 日高点之上，"
                                 "上方没有可参照的均线压力——<b>越涨越减</b>，减 <b>1/3～1/2</b>，"
                                 "等回落有价差再接回来，别在高位追加买入。")
                if ma5:
                    items.append(f"<b>底线看 MA5（{f2(ma5)}）</b>：重新跌回它下方，说明修复失败，直接转按下跌通道处理。")
                watch.append("修复途中只做「越涨越减」，不做「越涨越追」。")
                watch.append(f"反弹到 {'MA10 ' + f2(ma10) if _tg and _tn == 'MA10' else _tn} 附近先减一档。")
            else:
                head, tone2 = "趋势还没走出来：先等一个明确的反抽或回落到位", "info"
                items.append(f"{tr['label']}——{tr['why']}")
                items.append("均线还没形成方向，这时候做反T容易两头挨打：<b>先不动</b>，等反抽到均线附近再减，"
                             "或等跌出空间再接。")
                watch.append("等均线给出方向，再按「先减 → 接回」两步做。")

    elif cur_kind in ("stop_loss", "fan_sell", "zheng_sell"):
        # ---------- 反T第一步：先减 ----------
        kd = cur_kind
        _why = {"stop_loss": "趋势破位 / 日内暴跌预警",
                "fan_sell": "反抽到末端",
                "zheng_sell": "反弹到位"}[kd]
        _tg = _trig(kd)
        if tk == "down":
            head, tone2 = "反T第一步：先减（下跌通道里减完，等它跌稳再接回）", "danger"
        elif tk == "range":
            head, tone2 = "反T第一步：先减一档（横盘里在上沿减，回到下沿再接）", "warn"
        else:
            head, tone2 = "反T第一步：先减一档（趋势在修复，别砍光，减完等回落接）", "warn"
        items.append(f"{tr['label']}——{tr['why']}")
        items.append(f"<b>为什么现在减</b>：{_why}" + (f"（{_tg}）" if _tg else "") + "。")
        if tk == "down":
            items.append("<b>减多少</b>：<b>一半以上</b>——重仓的减到能睡着为止；短线仓可以先出，底仓留一部分。"
                         "这不是清仓认亏，是<b>先卖后买</b>的第一步。")
            items.append("<b>不抄底、不摊平</b>——通道没走完，接刀等于给亏损加杠杆。")
        elif tk == "range":
            items.append("<b>减多少</b>：先减 <b>1/3</b>，别一次砍光。横盘里就是「上沿减、下沿接」，"
                         "这一段差价拿到手，成本就下来了。")
            if lo20:
                items.append(f"<b>下沿在哪</b>：区间下沿 <b>{f2(lo20)}</b> 附近站住了，再把减掉的接回来；"
                             f"有效跌破下沿 → 性质变了，按下跌通道处理。")
        else:
            items.append("<b>减多少</b>：减 <b>1/3～1/2</b>，把仓位降下来，别在这里把筹码全交出去。")
            if ma10:
                items.append(f"<b>能减更高的位置</b>：反弹到 MA10（{f2(ma10)}）或前高附近再减一部分，"
                             f"减得越高，接回的价差越大。")
        _sp = {"t": spread["t"], "sell": spread["sell"]} if spread else None
        if not _sp and sell:
            _sp = {"t": sell.get("t"), "sell": sell.get("price")}
        items += _back_items(_sp)
        if held:
            items.append(f"你这只票是亏的（<b>{pnl_v:+.2f}%</b>）：减完不要立刻接回来，"
                         f"<b>要接就必须比你减得更低</b>，不然越做成本越高。")
        watch.append("减完继续跌，不要因为「已经跌很多了」去抢反弹。")
        watch.append("趋势修复前出现的接回点，只当参考，不拿来补仓。")

    elif not reduced:
        # ---------- 有买点/命中，但今天没减过 → 这一笔不是接回，是加仓 ----------
        # 🔑 2026-11-09 晚·用户质问复旦张江：首次添加的票，要回答的是技术面
        #    「现在该不该先卖一档」，而不是「今天系统没给卖点，所以不接」。
        #    所以这里不评价买点，直接按第一步给「先减」的判断和价位。
        head = "反T第一步：现在不是买点——今天没减过，买进去就是加仓"
        tone2 = "warn"
        items.append(f"{tr['label']}——{tr['why']}")
        if it.get("hit") or _passed == 3:
            items.append("技术面<b>已经够减仓条件</b>（破五 + 5 分双背离 + 15 分金叉都成立）："
                         "该减，但要减在<b>上方压力位滞涨</b>处，不在现在这个位置。")
        elif _passed is not None:
            items.append("三关只过了 <b>%d/3</b>，还没到减仓条件，先不动。" % _passed)
        # 只把「在现价上方」的价位当减仓位；已经在下方的不算压力（否则让学员在更低处减）
        _px_now = num(price) or 0.0
        _lv = []
        for _nm, _v in (("MA10", ma10), ("MA20", ma20), ("20 日高点", hi20)):
            if _v and _px_now and num(_v) > _px_now * 1.003:
                _lv.append("%s（%s）" % (_nm, f2(_v)))
        if _lv:
            items.append("<b>要减就等</b>：" + "、".join(_lv) +
                         " 附近冲高滞涨时减 <b>1/3～1/2</b>；中间位置不减。")
        else:
            items.append("<b>要减就等</b>：它冲到上方滞涨、涨不动了再减 <b>1/3～1/2</b>；"
                         "现在这个位置不减。")
        items.append("<b>减完再谈接回</b>：跌到减仓价下方 <b>3% 以上</b>、又站回 MA5 放量，"
                     "才<b>等量接回</b>。")
        watch.append("今天没减过就别买——这一笔买进去是加仓，不是接回。")
        if _lv:
            watch.append("盯 %s：到位置才减，中间不追。" % "、".join(_lv))

    else:  # BUY 且今天减过 —— 反T第二步：接回
        blocked, good = [], []
        if spread:
            if spread["pct"] >= -1.0:
                gap = (f"高了 {spread['pct']:.2f}%" if spread["pct"] >= 0
                       else f"基本持平（{spread['pct']:+.2f}%）")
                blocked.append(f"现价 {f2(spread['now'])} 比今天 {spread['t']} 提示的减仓位 "
                               f"{f2(spread['sell'])} {gap}，<b>没有价差、白贴手续费</b>")
            elif spread["pct"] > -3.0:
                blocked.append(f"只比 {spread['t']} 的减仓位低 <b>{abs(spread['pct']):.2f}%</b>，"
                               f"扣掉双边费用（约 0.1%~0.2%）基本白做")
            else:
                good.append(f"比 {spread['t']} 的减仓位低 <b>{abs(spread['pct']):.2f}%</b>，价差够做一轮")
        else:
            # 正常走不到这里（上面已按「今天没减过」分流）；留作兜底，措辞也不能说成
            # 「今天没给卖点所以不接」——那是把今天的信号状态错当成不接的理由。
            blocked.append("今天那次减仓<b>没记到减仓价</b>，算不出价差——没有价差就不当接回做")
        if premise_ok:
            if ma5:
                good.append(f"已站回 MA5（{f2(ma5)}）上方，破五修复")
        else:
            if ma5 and num(price):
                d = (num(price) - num(ma5)) / num(ma5) * 100.0
                blocked.append(f"<b>破五没修复</b>：现价还在 MA5（{f2(ma5)}）下方 {abs(d):.2f}%，趋势没转")
            else:
                blocked.append("<b>破五没修复</b>，趋势没转")
        if not vol_ok:
            blocked.append("量能没跟上（缩量），涨不远")

        if blocked:
            head, tone2 = "反T第二步·先不接：" + blocked[0], "warn"
            # 标题已经把第一条理由说完了，正文不再抄一遍（原来同一句上下连显示两次）；
            # 只有还存在别的阻塞原因时，才在正文补上剩下的。
            if len(blocked) > 1:
                items.append("另外还不满足：" + "；".join(blocked[1:]) + "。")
            if good:
                items.append("支持的一面：" + "；".join(good) + "。")
            items.append("<b>这不算错过</b>：反T赚的就是「先卖后接」的差价，价差不够就不做，"
                         "宁可空着等下一次反抽，也别把刚减下来的钱买回去套住。")
            if ma5:
                watch.append(f"盯 <b>MA5 {f2(ma5)}</b>：站回上方且放量，这个接回点才算数。")
            watch.append("跌破前低不接；缩量反弹不接。")
        else:
            head, tone2 = "反T第二步·可以接回：条件齐了", "ok"
            items.append("理由：" + "；".join(good) + "。")
            items.append("执行：接<b>等量</b>回来（上次减掉多少接多少），不追、不满仓——"
                         "接回是把成本摊下来，不是加仓。")
            if ma5:
                watch.append(f"接回之后反弹到 MA5（{f2(ma5)}）上方或前高附近，再减一档，这就是下一轮。")
            watch.append("接了不涨、又跌回 MA5 下方 → 把这一笔再减掉，不往下摊。")
        if profit:
            items.append("这一页不填成本：只按价格和信号接线，赚的是价差；"
                         "想看自己亏多少，去解套页填一次成本。")

    # 2026-11-09 晚：卡片上方本来就有「未填持仓成本」整块讲得很细，
    # 这里再补一条就是同一件事说两遍，已删除（保留上面那段即可）。

    # 🚨 出门前最后一道：所有要发给学员的文字（处境 / 趋势 / 动作 / 盯盘）都用真实数据
    #    复算一遍，任何一条断言对不上就降级。这里是唯一出口（页面 + 推送共用本函数）。
    return factguard.guard_guide({"pos": pos, "trend": tr,
                                  "act": {"head": head, "tone": tone2, "items": items},
                                  "watch": watch, "spread": spread,
                                  # 🚨 不再下发任何止损线 / 止损价（stop 恒为 None）。
                                  "stop": None,
                                  "pnl": (pnl_v if pnl_v is not None else None)}, it)


# ---------------------------------------------------------------- 盯盘区 / 观察区
# 2026-11-11 用户要求（原话）：
#   「搜索一只票，适合做 T 就进盯盘区、帮它盯 T 点；不适合做 T / 做 T 很难解套 /
#    下跌通道，就不盯 T 点。两个区域明显分开，每只票编号，每只都写清
#    当下状态 + 下一步等什么信号才能做 T。」
#
# 判定顺序 = 优先级（fail-closed：拿不到证据一律进观察区，绝不在观察区喊动作）：
#   【盯盘区 = 今天就有 T 点，你要动手或正等着接回】
#   ① 有活的反T卖出信号（闸门已放行）→ 盯盘：现在就减（卖出永远不藏）
#   ② 反抽已到（下跌通道但已高出 MA5 3%）→ 盯盘：就地减
#   ③ 接回条件成立（三关全过 + 价差够）→ 盯盘：现在接
#   ④ 今天减过、正等价差接回            → 盯盘：盯接回价
#   ⑤ 三关全过但今天没减过              → 盯盘：等上方减仓位（不是加仓）
#   【观察区 = 今天没有可执行的点，只等条件】
#   ⑥ 卖出信号被闸门拦住（水下/破均价/反抽太浅）→ 观察：等反抽到某个价
#   ⑦ 下跌通道、反抽还没走出来          → 观察：等反抽
#   ⑧ 横盘中间位                       → 观察：等走到边沿
#   ⑨ 20 日振幅太小                    → 观察：做了也吃不到 3% 价差
#   ⑩ 数据没取到 / 趋势未明              → 观察：先刷新、先等方向
#
# 🚨 分区只决定「页面放哪、此刻盯不盯即时点」，不产生、也不取消任何买卖信号
#    （信号仍由 engine + 减仓闸门决定，内核一字未动）。
MIN_AMP20 = 8.0      # 20 日振幅 < 8% → 减一档再低接的 3% 价差吃不到，进观察区
EDGE_POS = 0.22      # 现价落在区间上下沿 22% 以内 → 算「已到边沿」
_ZONE_ORDER = {"sell": 0, "rebound": 1, "buy": 2, "hold": 3, "trim": 4,
               "edge": 5, "trend": 6,
               "limitdn": 19, "gated": 20, "down": 21, "mid": 22, "flat": 23,
               "unknown": 24, "data": 25}
_WATCH_KEYS = ("sell", "rebound", "buy", "hold", "trim", "edge", "trend")


def t_plan(it: dict, guide: dict = None) -> dict:
    """把一只票判进「盯盘区」或「观察区」，并写清当下状态 + 下一步等什么。

    纯呈现层：只读 it / guide 里已有的字段，不重算任何战法判据。
    返回 {zone, key, tag, tone, state:{text,tone}, wait:{text}, next_px}
    """
    def num(v):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if f == f else None

    def f2(v):
        v = num(v)
        return "—" if v is None else "%.2f" % v

    def rel(px, line, name):
        """现价相对某条线的位置；贴得太近就只说「贴着」，绝不说错方向。"""
        if px is None or line is None:
            return ""
        gap = (px / line - 1) * 100.0
        if abs(gap) < 0.3:
            return "贴着 %s（%s）" % (name, f2(line))
        return "在 %s（%s）%s %.1f%%" % (name, f2(line),
                                        "上方" if gap > 0 else "下方", abs(gap))

    def pack(zone, key, tag, tone, state, wait, next_px=None):
        return {"zone": zone, "key": key, "tag": tag, "tone": tone,
                "state": {"text": state, "tone": tone},
                "wait": {"text": wait},
                "next_px": next_px}

    def _half_ok(px, wp, hv):
        """0.5 位值不值得提：要在现价上方一截（已到过就不提）、又不能远得够不着，
        且不低于闸门等待价（否则「站上 X 才减」和「0.5 位减」两句话打架）。
        12% 上限是 2026-11-16 兴森科技跌停日加的：它本轮 0.5 位离现价 50% 远，
        写「36.53 是更稳的减仓区」就是一句学员永远等不到的话。"""
        if hv is None or px is None or hv <= px * 1.01 or hv > px * 1.12:
            return False
        return wp is None or hv >= wp * 1.005

    g = guide if isinstance(guide, dict) else (it.get("guide") or {})
    tr = (g.get("trend") or {}) or trend_of(it)
    tkey = tr.get("key") or "unknown"
    tlabel = tr.get("label") or "趋势待确认"
    act = g.get("act") or {}
    ts = it.get("t_signals") or {}
    gate = ts.get("gate") or {}
    price = num(it.get("price"))
    ma5, ma10 = num(it.get("ma5")), num(it.get("ma10"))
    ma20, hi20, lo20 = num(it.get("ma20d")), num(it.get("hi20")), num(it.get("lo20"))
    # 主跌波段 0.5 反抽位（summarize 算的呈现层数据；认不出波段时字段缺省 → 不提）
    half = num(it.get("half_retrace"))
    gates = it.get("gates") or {}
    passed = gates.get("passed")
    nodes = norm_tlog(it.get("tlog") or [])
    sell_n = next((x for x in nodes if x["action"] == "SELL"), None)
    sp = num(sell_n.get("price")) if sell_n else None
    reduced = bool(sell_n)
    live_sell = [k for k in ("stop_loss", "fan_sell", "zheng_sell")
                 if (ts.get(k) or {}).get("active")]
    cur = ""
    for _k in ("stop_loss", "fan_sell", "zheng_sell", "fan_buy"):
        if (ts.get(_k) or {}).get("active"):
            cur = _k
            break
    if not cur and it.get("hit"):
        cur = "hit"
    buy_ok = bool(act.get("tone") == "ok") and passed == 3

    # ---- 跌停判定（呈现层）----
    # 兴森科技跌停日（2026-11-16）暴露：通用文案会让跌停票写着「等反抽到昨收 27.00
    # 上方才减」——等于让学员等涨 11%，荒诞。跌停封死时反T两步（先减→接回）根本
    # 无从谈起：跌停价上追卖只会排队成交在地板，正确做法是等开板后的反抽。
    vwap = num(it.get("vwap"))
    ldn = num(it.get("limit_dn_px"))
    if ldn is None:
        _pc = num(it.get("prev_close"))
        _cd = str(it.get("code") or "")
        if _pc and _pc > 0:
            _lbpct = 0.20 if _cd.startswith(("300", "301", "688", "689")) else 0.10
            ldn = round(_pc * (1 - _lbpct), 2)
    # 贴着跌停价 = 现价高出跌停价不足 0.2%（24.31 vs 24.30 这种）
    limit_hit = bool(ldn and price and price <= ldn * 1.002)

    # ① 数据没取到：不猜、不给点
    if it.get("error") or price is None:
        # 2026-11-16 加：上次成功取数时间。当天 14:05 扫描成功、15:08 全失败，
        # 页面只剩一句冷冰冰的「没取到」，学员连哪个时点的数据失效都不知道。
        _sa = str(it.get("summary_at") or "")
        _prev = ("上次成功取数是 %s，那个时点的信号与微信推送仍然有效；"
                 % _sa[11:16]) if len(_sa) >= 16 else ""
        return pack("observe", "data", "数据待更新", "unknown",
                    "本次没取到行情" + ("（%s）" % it.get("error") if it.get("error") else ""),
                    "%s点「🔄 刷新监测」重新取数；行情没回来之前，不给任何做T点。" % _prev)

    # ② 有活的卖出信号：一定进盯盘（绝不因为趋势不好把卖出藏进观察区）
    if live_sell:
        _why = {"stop_loss": "技术离场·日内破位或暴跌预警",
                "fan_sell": "反抽到末端", "zheng_sell": "反弹到位"}.get(live_sell[0], "卖出信号成立")
        # 减多少要跟着趋势走：下跌通道才允许减一半以上，修复途中减一半容易把筹码交在地板上
        _how = {"down": "重仓的减到<b>一半以下</b>",
                "range": "先减 <b>1/3</b>，别一次砍光",
                "up": "减 <b>1/3～1/2</b>，别砍光"}.get(
                    tkey, "减 <b>1/3～1/2</b>，别砍光")
        # 「为什么现在减」放进行动句里，状态行只留「趋势 + 现价」——
        # 状态行塞括号会把手机上的短句挤成两行断词（2026-11-11 线上实测）
        if limit_hit:
            # 跌停日的技术离场：信号真实成立（卖出永远不藏），但执行上不能在
            # 跌停价挂单——排队长队 + 成交即地板。开板反抽站上均价才是减的点。
            _how2 = _how
            _vwap_txt = ("站上今日均价（%s）、涨不动了" % f2(vwap)) if vwap \
                else "站上今日均价、涨不动了"
            return pack("watch", "sell", "先减一档 · 别追跌停价", "danger",
                        "<b>%s</b> · 现价 %s 贴着跌停价（%s）"
                        % (tlabel, f2(price), f2(ldn)),
                        "技术离场信号成立，但<b>跌停价上不追卖</b>——挂单只会排队"
                        "成交在地板上；等<b>开板后的反抽</b>：%s，再减一档（%s）。"
                        "明天若继续一字跌停，等第一个放量反抽再减。"
                        % (_vwap_txt, _how2))
        return pack("watch", "sell", "先减一档", "danger",
                    "<b>%s</b> · 现价 %s" % (tlabel, f2(price)),
                    "现在就减一档（%s）：%s；减完等比 %s 低 3%% 以上、并站回 MA5%s放量，再接回。"
                    % (_why, _how, f2(price), "（%s）" % f2(ma5) if ma5 else ""))

    # ②.5 跌停日（没有活卖出信号）：今天没有任何可执行点 → 观察区最前
    # 跌停票走通用 gated / down 文案会说「等反抽到昨收 X 才减」——那是等涨 9~11%；
    # 跌停日的真话是：反T两步今天无从谈起，等开板反抽，明天继续跌停就等放量反抽。
    if limit_hit and not live_sell:
        _vwap_txt = ("站上今日均价（%s）" % f2(vwap)) if vwap else "站上今日均价"
        return pack("observe", "limitdn", "今日跌停 · 不动手", "danger",
                    "<b>今日跌停</b> · 现价 %s 贴着跌停价（%s）"
                    % (f2(price), f2(ldn)),
                    "跌停封死时反T两步无从谈起，跌停价上更<b>不追卖</b>——卖出永远"
                    "不追在地板上；等<b>开板后的反抽</b>：%s、涨不动了，才轮到先减"
                    "一档；明天若继续跌停，就等第一个放量反抽。" % _vwap_txt)

    # ③ 反抽已经走到位（下跌通道里最容易被说反的一件事)
    gap5 = (price / ma5 - 1) if ma5 else None
    if tkey == "down" and gap5 is not None and gap5 >= 0.03 and not reduced:
        return pack("watch", "rebound", "反抽已到 · 就地减", "danger",
                    "下跌通道里的反抽已经走出来：现价 %s 高出 MA5（%s）%.1f%%"
                    % (f2(price), f2(ma5), gap5 * 100),
                    "就在这一档减 1/3～1/2；减完守住 MA5（%s），跌回它下方才算这波反弹失败。"
                    % f2(ma5))

    # ④ 接回条件成立
    if reduced and cur in ("fan_buy", "hit") and buy_ok:
        _d = ""
        if sp:
            _pc = (price / sp - 1) * 100.0
            _d = "，比今天 %s 的减仓价 %s 低 %.1f%%" % (sell_n.get("t") or "那次", f2(sp), abs(_pc))
        return pack("watch", "buy", "可以接回", "ok",
                    "三关全过 · 现价 %s%s" % (f2(price), _d),
                    "接回<b>等量</b>（上次减掉多少接多少），不追、不满仓；接完等下一次反抽再减一档。")

    # ⑤ 卖出信号被闸门拦住（水下 / 破均价 / 反抽太浅）→ 观察区：今天不卖，等反抽到某个价
    #    🔑 2026-11-11 用户要求「不适合做T / 下跌通道 就不盯 T 点」：
    #    闸门在说话＝系统此刻明确「不许减」，也就是今天没有可执行的点，
    #    所以进观察区，把「等哪个价、等到干什么」写清楚；一旦反抽到位、闸门放行，
    #    这只票下一轮就自动进盯盘区并被推送。
    _gate_wins = bool(gate.get("blocked")) and not (
        reduced and cur in ("fan_buy", "hit"))
    if _gate_wins:
        _wp = num(gate.get("wait_px"))
        _h = str(gate.get("head") or "").replace("⏳ ", "").strip()
        # 掐掉重复的前缀；没有冒号时保持原样（否则 split 越界——2026-11-11 卖出守卫测试抓到过）
        if _h.startswith("现在不是减仓时点") and "：" in _h:
            _h = _h.split("：", 1)[1].strip()
        # 🔑 2026-11-11 真实池子验出：原来不管什么原因都套一句「水下减＝卖在地板上」，
        #    可恒润股份被拦住的原因是「反抽太浅」、沪深300ETF 也是「反抽太浅」——
        #    把水下的话安到它们头上，就是又一句与事实不符的描述。按闸门 phase 分开说。
        _tail = {"underwater": "水下减＝卖在地板上，等它站上去再说。",
                 "below_vwap": "没过今日均价，这波算不上真反抽，先不动。",
                 "weak_rebound": "反抽太浅，这时候减了也接不回便宜的，先不动。",
                 "open": "开盘形态还没成形，等 10:00 以后再看。",
                 "data_unreliable": "行情没取全就不给方向，先刷新。",
                 "read_check": "复核没过，先刷新再按信号做。"}.get(
                     str(gate.get("phase") or ""), "位置不对就不动手。")
        _base = ("等反抽到 %s 上方、站住不回落才减一档；站不上去就一直不动"
                 % f2(_wp)) if _wp else "等反抽到均价 / 5 日均线上方站稳了才减一档"
        _txt = _base + "——" + _tail
        # 主跌波段 0.5 位只在「比现价高一截、又不和闸门价打架」时提（回测：0.5 位接回率最高）。
        # 放在原因尾巴之后单独成句，别插在「——水下减…」中间把因果打断。
        if half and price and _half_ok(price, _wp, half):
            _txt += "另外，本轮跌幅 0.5 位（%s）附近滞涨，是更稳的减仓区。" % f2(half)
        return pack("observe", "gated", "现在不卖 · 等反抽", "warn",
                    "<b>%s</b>%s" % (tlabel, ("　" + _h) if _h else ""),
                    _txt, _wp)

    # ⑥ 今天减过、正在等价差
    if reduced:
        if sp:
            _pc = (price / sp - 1) * 100.0
            _st = "今天 %s 减在 %s，现价 %s（比减仓价 %+.1f%%）" % (
                sell_n.get("t") or "那次", f2(sp), f2(price), _pc)
            _w = ("先不接：等跌破 %s（比减仓价低 3%%）且站回 MA5%s放量，再接回等量。"
                  % (f2(sp * 0.97), "（%s）" % f2(ma5) if ma5 else ""))
        else:
            _st = "今天减过一档（没记到减仓价），现价 %s" % f2(price)
            _w = "先不接：要接就必须比你这次减仓价更低、并站回 MA5 放量。"
        return pack("watch", "hold", "已减 · 等接回", "warn", _st, _w,
                    sp * 0.97 if sp else None)

    # ⑦ 三关全过但今天没减过：这一笔买进去是加仓，不是接回
    if it.get("hit") or passed == 3:
        _lv = []
        for _nm, _v in (("MA10", ma10), ("MA20", ma20), ("20 日前高", hi20)):
            if _v and _v > price * 1.003:
                _lv.append("%s（%s）" % (_nm, f2(_v)))
        return pack("watch", "trim", "等减仓位", "warn",
                    "三关全过，但今天还没减过 —— 现在买进去是<b>加仓</b>不是接回 · 现价 %s"
                    % f2(price),
                    ("等它冲到 %s 附近滞涨时先减一档；中间位置不减、也不买。" % "、".join(_lv))
                    if _lv else
                    "等它冲到上方滞涨、涨不动了先减一档；中间位置不减、也不买。",
                    ma10 if ma10 and ma10 > price else None)

    # ⑧ 下跌通道：反抽还没走出来 → 观察区（等反抽，不在此刻喊动作）
    if tkey == "down":
        _w = ("等反抽到 MA5（%s）上方、涨不动了才先减一档；没到这个位置就不动"
              "——现在减是卖在下跌里。" % f2(ma5)) if ma5 else \
             "等反抽到 5 日均线上方、涨不动了才先减一档；没到这个位置就不动。"
        if _half_ok(price, None, half):
            _w += "本轮跌幅 0.5 位（%s）附近滞涨，是更稳的减仓区。" % f2(half)
        return pack("observe", "down", "下跌通道 · 等反抽", "danger",
                    "下跌通道 · %s，均线还没修复" % rel(price, ma5, "MA5"),
                    _w, ma5)

    # ⑨ 波动空间不够：做了也吃不到 3% 价差
    if hi20 and lo20 and price and (hi20 - lo20) / price * 100 < MIN_AMP20:
        return pack("observe", "flat", "波动太小 · 暂不做T", "warn",
                    "近 20 天振幅只有 %.1f%%（%s~%s）：减一档再低接，3%% 价差常常吃不到"
                    % ((hi20 - lo20) / price * 100, f2(lo20), f2(hi20)),
                    "等振幅放大到 8% 以上、或出现放量突破，再谈做T；现在做一轮赚的不够手续费。")

    # ⑩ 横盘：到边沿才动手，中间不动
    if tkey == "range" and hi20 and lo20 and hi20 > lo20:
        pos_in = (price - lo20) / (hi20 - lo20)
        if pos_in >= 1 - EDGE_POS:
            return pack("watch", "edge", "到上沿 · 可减", "warn",
                        "横盘震荡 · 现价 %s 已到区间上沿 %s 附近" % (f2(price), f2(hi20)),
                        "上沿 %s 冲高滞涨就减一档；回落到下沿 %s 再接回。" % (f2(hi20), f2(lo20)),
                        hi20)
        if pos_in <= EDGE_POS:
            return pack("watch", "edge", "到下沿 · 等接", "warn",
                        "横盘震荡 · 现价 %s 已到区间下沿 %s 附近" % (f2(price), f2(lo20)),
                        "下沿 %s 站住了才接回；有效跌破就按下跌通道处理，先等反抽。" % f2(lo20),
                        lo20)
        return pack("observe", "mid", "横盘中间位 · 别动", "warn",
                    "横盘震荡 · 现价 %s 在 %s~%s 的中间位置" % (f2(price), f2(lo20), f2(hi20)),
                    "等到上沿 %s 先减、回到下沿 %s 再接；中间位置不减不接。" % (f2(hi20), f2(lo20)))

    # ⑪ 趋势修复中：等上方最近那道阻力减一档
    if tkey == "up":
        _tg = [(n, v) for n, v in (("MA10", ma10), ("MA20", ma20), ("20 日前高", hi20))
               if v and v > price * 1.005]
        _nm, _v = (_tg[0] if _tg else (None, None))
        return pack("watch", "trend", "修复中 · 等反弹位减", "info",
                    "<b>%s</b> · %s" % (tlabel, rel(price, ma5, "MA5")),
                    ("等反弹到 %s（%s）附近冲高滞涨就减一档；回落有 3%% 价差再接回。"
                     % (_nm, f2(_v))) if _tg else
                    "上方已没有均线压着：越涨越减 1/3～1/2，不追高；回落有 3% 价差再接回。",
                    _v)

    # ⑫ 兜底：趋势还没走出来
    return pack("observe", "unknown", "趋势未明 · 先等", "unknown",
                "均线还没给出方向 · 现价 %s" % f2(price),
                "等它站回 MA5 或跌破前低、方向明了再谈做T；现在两边都容易挨打。")


def state(uid: str = LEGACY_UID, mode: str = None) -> dict:
    """给前端的池子状态：成员 + 摘要 + 是否需要刷新（跨日 或 盘中超 90 分钟未刷新）

    mode（2026-11-09）：两个页面完全分开后，各自只看自己那一半——
        "jietuo" → 只要解套票（手里有仓、填了成本）
        "profit" → 只要做T盯盘票（没仓、只看买卖点）
    同一学员的一池子按 mode 切成两组，页面互不可见；None = 不过滤（推送/兼容旧调用）。
    """
    uid = clean_uid(uid)
    d = load(uid)
    today = time.strftime("%Y-%m-%d")
    tlogs = tlog_today(uid)     # 当日T点轨迹：{code:[{t,kind,label,...}]}
    mode = mode if mode in ("jietuo", "profit") else None
    src_items = [x for x in d["items"]
                 if mode is None or (x.get("mode") or "jietuo") == mode]
    items = []
    for it in src_items:
        err = it.get("error")
        s = it.get("summary") or {}
        row = {
            "code": it["code"], "name": it.get("name", it["code"]),
            "added_at": it.get("added_at", ""),
            "scanned_at": it.get("scanned_at", ""),
            "summary_at": it.get("summary_at", ""),
            "tlog": tlogs.get(it["code"], []),
            "error": err, "error_at": it.get("error_at"),
            # stale = 本次扫描失败、卡片里展示的是「上一次成功」的数据，绝不能当作实时信号
            "stale": bool(err and s),
            "data_src": s.get("src") or it.get("data_src") or "",
            "level_up": bool(it.get("level_up")) and not err,
            "prev_level": it.get("prev_level"),
            # jietuo = 解套（要填成本）｜profit = 做T盯盘（不填成本，只看技术信号）
            "mode": it.get("mode") or "jietuo",
            **s,
            # 持仓成本与浮亏：只报客观幅度，**没有任何止损线**
            "cost": it.get("cost"),
            "cost_pnl": s.get("cost_pnl"),
            "cost_px_gap": s.get("cost_px_gap"),
        }
        # 🚨 读库时复核（第二道锁）：库里的摘要是「上次扫描那一刻」算的，可能是旧版本写的、
        #    也可能是数据不全时写的。只要摘要自带的实况字段过不了闸门，卖出信号一律剥掉，
        #    并把 gate 挂上——页面就只会说「现在不是减仓时点」，绝不可能照着旧数据喊减。
        if not err and isinstance(s, dict) and s:
            _why = sell_block_reason(s)
            if _why:
                _ts = s.get("t_signals")
                if isinstance(_ts, dict):
                    _bad = _assert_no_sell(_ts, ctx="state(%s)" % it["code"])
                    if _bad:
                        _safety_log("STATE_HEAL", "%s 摘要里的 %s 被读库复核剥掉：%s"
                                    % (it["code"], ",".join(_bad), _why))
                        _ts["gate"] = {
                            "allowed": False, "blocked": True, "phase": "read_check",
                            "head": "⏳ 现在不是减仓时点（复核未通过）",
                            "reason": "上次扫描的数据过不了减仓前检查：<b>%s</b>。" % _why,
                            "do": "点「🔄 刷新监测」重取行情；刷新前不要按减仓动作操作。",
                            "wait_px": s.get("prev_close") or s.get("vwap"),
                            "stats": {},
                        }
                        _ts["priority"] = _ts["gate"]["head"]
        # 处境化操作方案（页面与推送同一口径）：没有行情/数据过期时不给指令
        # 第二道事实闸门（幂等）：situation_guide 内部已过一遍，这里再拿本行最新数据复核一次，
        # 防止以后新增的取数/拼装路径绕过内部闸门 —— 学员看到的每个数字都必须对得上。
        row["guide"] = (factguard.guard_guide(
                            situation_guide(row, row.get("tlog") or []), row)
                        if not err and s else None)
        # 盯盘区 / 观察区 + 当下状态 + 下一步等什么（同样过事实闸门）
        row["plan"] = factguard.guard_plan(t_plan(row, row.get("guide")), row)
        items.append(row)
    # 排序：盯盘区在前（按紧迫度），观察区在后；同档再按等级与评分降序
    def key(x):
        p = x.get("plan") or {}
        return (0 if p.get("zone") == "watch" else 1,
                _ZONE_ORDER.get(p.get("key"), 50),
                -LEVEL_ORDER.get(x.get("level", "D"), 0), -(x.get("score") or 0))
    items.sort(key=key)
    # 🚨 分区不许藏卖出：有活的反T卖出信号却被判进观察区 → 记安全日志并强制改回盯盘区
    for _x in items:
        _p = _x.get("plan") or {}
        _ts = _x.get("t_signals") or {}
        if any((_ts.get(k) or {}).get("active")
               for k in ("stop_loss", "fan_sell", "zheng_sell")) \
                and _p.get("zone") != "watch":
            _safety_log("ZONE_LEAK", "%s 有活卖出信号却被判进观察区，已强制改回盯盘区"
                        % _x.get("code"))
            _p["zone"] = "watch"
    # 两区各自从 1 开始编号：学员一眼能数清「盯盘 2 只、观察 3 只」，也方便对照说「第 2 只」
    _nw = 0
    _no = 0
    for _x in items:
        _p = _x.get("plan") or {}
        if _p.get("zone") == "watch":
            _nw += 1
            _p["no"] = _nw
        else:
            _no += 1
            _p["no"] = _no

    # 命中/升级只认「本次成功取到行情」的标的——失败的不参与，避免用过期数据发信号
    fresh = [x for x in items if not x.get("error")]
    failed = [x for x in items if x.get("error")]

    need = False
    if items:
        if d.get("last_scan_date", "") != today:
            need = True
        elif any(not x.get("scanned_at") or x.get("error") for x in items):
            need = True
        elif _in_session():
            try:
                ts = time.mktime(time.strptime(d.get("last_scan", ""), "%Y-%m-%d %H:%M:%S"))
                need = (time.time() - ts) > 90 * 60
            except Exception:
                need = True

    # 旧版全局池还有股票、而本学员池为空 → 提示可一键导入（老用户升级不丢池）
    legacy_importable = False
    legacy_count = 0
    if uid != LEGACY_UID:
        st = load_store()
        lg = st["users"].get(LEGACY_UID) or {}
        legacy_count = len(lg.get("items") or [])
        # 判空看的是「整池」，不是当前 mode 这一半——否则两个页面会互相提示导入老池
        legacy_importable = bool(legacy_count and not d["items"])

    return {"items": items, "last_scan": d.get("last_scan", ""),
            # 数据保鲜哨兵用：前端算「数据年龄」以服务器时钟为准，不信任学员手机时间
            "server_now": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mode": mode,
            # 两区人数（前端标题条直接用，免得前端再数一遍口径不一致）
            "zone_watch": sum(1 for x in items
                              if (x.get("plan") or {}).get("zone") == "watch"),
            "zone_observe": sum(1 for x in items
                                if (x.get("plan") or {}).get("zone") != "watch"),
            # 两页完全分开后，本页为空但另一页有票时，前端可提示「到另一页去看」
            "other_count": len(d["items"]) - len(items) if mode else 0,
            "need_scan": need, "in_session": _in_session(),
            "data_src": d.get("data_src", ""),
            "hits": [x["code"] for x in fresh if x.get("hit")],
            "ups": [{"code": x["code"], "name": x["name"], "to": x.get("level"),
                     "from": x.get("prev_level")}
                    for x in fresh if x.get("level_up")],
            "failed": [{"code": x["code"], "name": x["name"],
                        "error": x.get("error"), "summary_at": x.get("summary_at", "")}
                       for x in failed],
            "today": today,
            "legacy_importable": legacy_importable, "legacy_count": legacy_count}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if cmd == "scan":
        force = "--force" in sys.argv
        if not force and not is_trading_day():
            print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 非交易日，跳过观察池扫描")
            sys.exit(0)
        r = scan(progress=lambda m: print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True))
        # 🚨 全军覆没 = 数据源被限流（腾讯 501 惩罚盒几十分钟一波），不是池子问题。
        #    2026-11-16 15:08 那轮就是这样：14:05 刚扫出兴森科技的离场信号，
        #    15:08 全失败把页面打成「数据待更新」。等 120 秒自动重试一次，
        #    让惩罚窗口尾巴上的扫描窗口不至于白跑（只重试一次，不无限等）。
        if r.get("total", 0) > 0 and r.get("scanned", 0) == 0 and r.get("errors"):
            print(f"[{time.strftime('%H:%M:%S')}] 🚨 全部扫描失败（疑似数据源限流），"
                  f"120 秒后自动重试一次…", flush=True)
            time.sleep(120)
            r = scan(progress=lambda m: print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True))
        print(json.dumps(r, ensure_ascii=False))
    elif cmd == "state":
        uid = sys.argv[2] if len(sys.argv) > 2 else LEGACY_UID
        print(json.dumps(state(uid), ensure_ascii=False, indent=1))
    elif cmd == "add":
        uid = sys.argv[4] if len(sys.argv) > 4 else LEGACY_UID
        print(json.dumps(add(uid, sys.argv[2]), ensure_ascii=False))
    elif cmd == "remove":
        uid = sys.argv[4] if len(sys.argv) > 4 else LEGACY_UID
        print("removed" if remove(uid, sys.argv[2]) else "not found")
    elif cmd == "audit":
        # 🚨 全库自查：找出「库里挂着卖点、但过不了减仓前检查」的条目。
        #    正常应为 0；不为 0 就说明有代码路径绕过了闸门，必须立刻停手排查。
        fix = "--fix" in sys.argv
        d = load_store()
        bad, total = [], 0
        for u, p in (d.get("users") or {}).items():
            for it in (p.get("items") or []):
                s = it.get("summary") or {}
                if not s:
                    continue
                total += 1
                ts = s.get("t_signals") or {}
                live_sells = [k for k in SELL_KEYS if (ts.get(k) or {}).get("active")]
                if not live_sells:
                    continue
                why = sell_block_reason(s)
                if why:
                    bad.append((u, it.get("code"), ",".join(live_sells), why))
                    if fix:
                        _assert_no_sell(ts, ctx="audit-fix(%s)" % it.get("code"))
        if fix and bad:
            save_store(d)
        print(json.dumps({"checked": total, "violations": len(bad),
                          "fixed": bool(fix and bad)}, ensure_ascii=False))
        for row in bad[:40]:
            print("  %s %s %s ← %s" % row)
        if bad:
            print("🚫 有 %d 条非法卖点%s，立即排查是哪条路径绕过了闸门"
                  % (len(bad), "" if fix else "（加 --fix 可先剥掉）"))
            sys.exit(1)
        print("✅ 全库自查通过：没有任何一条卖点绕过减仓前检查")
    else:
        print("用法: python3 watch.py scan [--force] | state [uid] | add <code> [uid] "
              "| remove <code> [uid] | audit [--fix]")
