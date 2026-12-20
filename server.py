# -*- coding: utf-8 -*-
"""解套做T系统 · 本地查询台服务（异步任务队列 + 静态页面 + 历史记录）"""
import json
import os
import re
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

import sys
BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from engine.signal_engine import analyze, pack_result, RISK_PRESETS  # noqa: E402
from engine import data_fetch as dt  # noqa: E402
import watch as W  # noqa: E402

STATIC_DIR = os.path.join(BASE, "static")
REPORTS_DIR = os.path.join(BASE, "reports")
os.makedirs(REPORTS_DIR, exist_ok=True)

# ---------------- 标的列表缓存（搜索联想） ----------------
_stock_list = {"ts": 0, "data": []}


def _load_stock_list(force=False):
    """搜索联想用的全量标的。数据源受限时回落到本地缓存 stocklist.json，
    保证服务器端「输入代码即联想」不会因单一数据源波动而失效。"""
    if not force and _stock_list["data"] and time.time() - _stock_list["ts"] < 7 * 86400:
        return _stock_list["data"]
    try:
        rows = dt.stock_list(force=force)
    except Exception:
        rows = []
    if rows:
        _stock_list["data"] = rows
        _stock_list["ts"] = time.time()
    return _stock_list["data"]


# ---------------- 任务队列 ----------------
_tasks = {}
_lock = threading.Lock()
_queue = []


def _log(task, msg):
    with _lock:
        task["logs"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")


def _worker_loop():
    while True:
        task = None
        with _lock:
            if _queue:
                task = _queue.pop(0)
        if task is None:
            time.sleep(0.4)
            continue
        with _lock:
            task["state"] = "running"
        kind = task.get("kind", "analyze")
        if kind == "scan":
            try:
                r = W.scan(uids_list=[task.get("uid") or W.LEGACY_UID],
                           codes_list=task.get("codes"),
                           progress=lambda m: _log(task, m))
                with _lock:
                    task["state"] = "done"
                    task["result"] = r
                _log(task, "观察池扫描任务结束")
            except Exception as e:
                traceback.print_exc()
                with _lock:
                    task["state"] = "error"
                    task["error"] = str(e)
                _log(task, f"失败：{e}")
            continue
        code = task["code"]
        try:
            _log(task, f"拉取 {code} 日线与 1/5/15/30 分钟K线（东方财富真实行情）…")
            res = analyze(code, risk=task.get("risk", "standard"),
                          cost=task.get("cost"))
            _log(task, "多周期背离检测完成，生成报告数据…")
            data = pack_result(res)
            # 2026-11-09 用户拍板：取消「止损线 / 止损幅度」口径。
            # 2026-11-11 修正：详情页原来只处理了「持仓止损」那一种优先级，
            #   zheng_sell 排在第一位时 banner 仍是引擎原文「🟢 正T T出：低吸加仓部分可T出」，
            #   rule / reasons 也没换词 —— 学员在池子里看到反T、点进来看到正T。
            #   现在统一走 watch.clean_tsig()，与观察池同一个函数、同一套口径。
            _ts = data.get("t_signals")
            if isinstance(_ts, dict):
                W.clean_tsig(_ts)
                # 反T闸门：水下 / 开盘 40 分钟内 / 均价下方 / 反抽太浅 → 不喊「先减」。
                # 详情页必须与观察池同一口径，否则池子里说「现在不卖」、点进去又喊卖。
                W.apply_revert_gate(_ts, res)
            fname = f"{code}_{time.strftime('%Y%m%d_%H%M%S')}.json"
            with open(os.path.join(REPORTS_DIR, fname), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            with _lock:
                task["state"] = "done"
                task["result"] = data
                task["file"] = fname
            _log(task, f"完成：{data['name']} 评分 {data['score']} · {data['action']}")
        except Exception as e:
            traceback.print_exc()
            with _lock:
                task["state"] = "error"
                task["error"] = str(e)
            _log(task, f"失败：{e}")


threading.Thread(target=_worker_loop, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, path):
        rel = path.lstrip("/") or "index.html"
        fp = os.path.abspath(os.path.join(STATIC_DIR, rel))
        if not fp.startswith(os.path.abspath(STATIC_DIR)) or not os.path.isfile(fp):
            self.send_response(404)
            self.end_headers()
            return
        ctype = {"html": "text/html; charset=utf-8", "js": "text/javascript",
                 "css": "text/css", "png": "image/png", "ico": "image/x-icon"}
        ext = fp.rsplit(".", 1)[-1].lower()
        with open(fp, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        # 两个完全独立的页面（2026-11-09 用户拍板）：
        #   /         → 我要解套（填代码 + 持仓成本）
        #   /t.html   → 我要做T赚钱（只填代码，不问成本）
        # 两页放同一层级，是为了相对路径（api/、badge.png、guide_t.html）完全通用；
        # 若放进 /t/ 子目录，所有相对请求都会 404。
        if u.path in ("/", "/index.html"):
            return self._serve_static("/index.html")
        # 带尾斜杠的别名统一 301 回不带斜杠的写法：
        # 因为页面里全是相对路径（api/、badge.png），一旦地址末尾多一层斜杠，
        # 相对请求就会变成 /jietuo/t/api/... 全部 404。
        if u.path.endswith("/") and u.path.rstrip("/") in ("/t", "/zt", "/profit"):
            self.send_response(301)
            self.send_header("Location", "../" + u.path.strip("/"))
            self.end_headers()
            return
        if u.path in ("/t.html", "/t", "/zt", "/profit"):
            return self._serve_static("/t.html")
        if u.path == "/api/ping":
            return self._json({"ok": True, "name": "解套做T系统"})
        if u.path == "/api/search":
            kw = unquote(q.get("q", [""])[0]).strip()
            rows = _load_stock_list()
            if not rows:
                # 降级：直接反查名称
                code, is_idx = dt.normalize_code(kw)
                if code:
                    return self._json({"results": [{"code": code, "name": dt.fetch_name(code, is_idx)}]})
                return self._json({"results": []})
            if not kw:
                return self._json({"results": rows[:8]})
            hits = [r for r in rows if kw in r["code"] or kw in r["name"]][:10]
            return self._json({"results": hits})
        if u.path == "/api/watch/list":
            return self._json(W.state(unquote(q.get("uid", [""])[0]),
                                      mode=unquote(q.get("mode", [""])[0]) or None))
        if u.path == "/api/bind/status":
            return self._json(W.bind_status(unquote(q.get("uid", [""])[0])))
        if u.path == "/api/prefs":
            uid = unquote(q.get("uid", [""])[0])
            rk = W.prefs_get(uid)
            return self._json({"risk": rk, "label": W.RISK_LABELS.get(rk, "标准"),
                               "levels": W.RISK_LEVELS,
                               "preset": RISK_PRESETS.get(rk, RISK_PRESETS["standard"]),
                               # 三档阈值全量下发给前端展示，避免页面把 5/8/12% 硬编码后与引擎漂移
                               "presets": {k: {"cost_sl_drop": v["cost_sl_drop"],
                                               "sl_day_drop": v["sl_day_drop"]}
                                           for k, v in RISK_PRESETS.items()}})
        if u.path == "/api/tasks":
            ids = unquote(q.get("ids", [""])[0]).split(",")
            out = []
            with _lock:
                for tid in ids:
                    t = _tasks.get(tid)
                    if not t:
                        continue
                    out.append({"id": tid, "state": t["state"], "logs": t["logs"][-6:],
                                "error": t.get("error"),
                                "result": t.get("result") if t["state"] == "done" else None})
            return self._json({"tasks": out})
        if u.path == "/api/history":
            files = sorted(f for f in os.listdir(REPORTS_DIR) if f.endswith(".json"))[-20:]
            items = []
            for fn in reversed(files):
                try:
                    with open(os.path.join(REPORTS_DIR, fn), encoding="utf-8") as f:
                        d = json.load(f)
                    items.append({"file": fn, "code": d["code"], "name": d["name"],
                                  "score": d["score"], "level": d["level"],
                                  "action": d["action"], "last_time": d["last_time"]})
                except Exception:
                    pass
            return self._json({"items": items})
        return self._serve_static(u.path)

    def do_POST(self):
        u = urlparse(self.path)
        # ---------- 观察池：加入 / 移出 / 扫描 / 导入旧池 / 绑定微信推送 ----------
        if u.path in ("/api/watch/add", "/api/watch/remove", "/api/watch/scan",
                      "/api/watch/cost", "/api/watch/import_legacy",
                      "/api/bind/save", "/api/bind/test",
                      "/api/bind/remove", "/api/prefs/save"):
            try:
                n = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                payload = {}
            uid = W.clean_uid(payload.get("uid", ""))
            # 加固：加/删自选必须带 uid；空 uid 说明是旧缓存页面（历史 bug 会静默写进 legacy 池）
            if u.path in ("/api/watch/add", "/api/watch/remove", "/api/watch/cost") and not payload.get("uid"):
                return self._json({"ok": False,
                                   "error": "页面版本较旧，请刷新页面后重试"}, 400)
            try:
                if u.path == "/api/watch/add":
                    code = str(payload.get("code", "")).strip()
                    name = payload.get("name") or None
                    # 两个页面完全分开：jietuo 解套（要填成本）｜profit 做T赚钱（不填成本）
                    m = payload.get("mode") or "jietuo"
                    it = W.add(uid, code, name, mode=m)
                    if it.get("conflict"):
                        other = "做T赚钱" if it["conflict"] == "profit" else "我要解套"
                        return self._json({
                            "ok": False, "conflict": it["conflict"],
                            "error": f"这只票已经在你「{other}」页的名单里了。"
                                     f"同一只票只留一份档案，请到「{other}」页操作；"
                                     f"要在这边加，先从那一页移出。"}, 400)
                    return self._json({"ok": True, "item": it, "state": W.state(uid, mode=m)})
                if u.path == "/api/watch/remove":
                    ok = W.remove(uid, str(payload.get("code", "")).strip())
                    return self._json({"ok": ok, "state": W.state(uid, payload.get("mode"))})
                if u.path == "/api/watch/cost":
                    r = W.set_cost(uid, payload.get("code"), payload.get("cost"))
                    if not r.get("ok"):
                        return self._json(r, 400)
                    return self._json({"ok": True, "cost": r["cost"],
                                       "state": W.state(uid, payload.get("mode") or "jietuo")})
                if u.path == "/api/watch/import_legacy":
                    r = W.import_legacy(uid)
                    if isinstance(r, dict) and r.get("state") is not None:
                        r["state"] = W.state(uid, payload.get("mode") or "jietuo")
                    return self._json(r)
                if u.path == "/api/bind/save":
                    info = W.bind_save(uid, str(payload.get("token", "")))
                    return self._json({"ok": True, **info})
                if u.path == "/api/bind/remove":
                    ok = W.bind_remove(uid)
                    return self._json({"ok": ok, "bound": False})
                if u.path == "/api/prefs/save":
                    rk = payload.get("risk")
                    if rk not in W.RISK_LEVELS:
                        return self._json({"ok": False,
                                           "error": "风险档无效（应为 conservative/standard/aggressive）"}, 400)
                    return self._json({"ok": True, **W.prefs_save(uid, rk)})
                if u.path == "/api/bind/test":
                    rec = W.bind_get(uid)
                    if not rec or not rec.get("token"):
                        return self._json({"ok": False,
                                           "error": "还没有绑定 Token，请先粘贴保存"}, 400)
                    from watch_monitor import pushplus
                    ok = pushplus(rec["token"], "✅解套做T系统 · 绑定成功（测试消息）",
                                  f"恭喜！你的微信推送已经绑定成功。<br/>"
                                  f"以后观察池里出现「可做T / 形态升级」信号，"
                                  f"会第一时间推到这个微信。<br/>"
                                  f"测试时间：{time.strftime('%Y-%m-%d %H:%M:%S')}<br/>"
                                  f"<a href='https://saidao.yanming.site/jietuo/'>打开解套系统</a>")
                    if not ok:
                        return self._json({"ok": False,
                                           "error": "pushplus 返回失败：Token 可能不对，请重新复制"})
                    return self._json({"ok": True})
                # scan：只扫当前学员的池子；已有进行中的扫描则复用，避免重复请求
                if not W.load(uid)["items"]:
                    return self._json({"ok": False, "error": "观察池为空，请先加入自选"}, 400)
                with _lock:
                    for tid, t in _tasks.items():
                        if (t.get("kind") == "scan" and t.get("uid") == uid
                                and t["state"] in ("queued", "running")):
                            return self._json({"id": tid, "reuse": True})
                codes = payload.get("codes")
                tid = uuid.uuid4().hex[:12]
                task = {"kind": "scan", "uid": uid, "codes": codes, "state": "queued",
                        "logs": [], "result": None}
                with _lock:
                    _tasks[tid] = task
                    _queue.append(task)
                return self._json({"id": tid, "reuse": False})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 400)
        if u.path != "/api/analyze":
            return self._json({"error": "not found"}, 404)
        try:
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._json({"error": "bad json"}, 400)
        code, is_idx = dt.normalize_code(str(payload.get("code", "")))
        if not code:
            return self._json({"error": "请输入 6 位代码，如 600519 / 999999"}, 400)
        tid = uuid.uuid4().hex[:12]
        task = {"code": code, "risk": payload.get("risk", "standard"),
                "cost": payload.get("cost"),
                "state": "queued", "logs": [], "result": None}
        with _lock:
            _tasks[tid] = task
            _queue.append(task)
        name = dt.fetch_name(code, is_idx)
        return self._json({"id": tid, "code": code, "name": name})


def main(port=8790):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"解套做T系统运行中: http://127.0.0.1:{port}")
    srv.serve_forever()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8790)
    main(ap.parse_args().port)
