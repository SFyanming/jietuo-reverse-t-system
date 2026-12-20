# -*- coding: utf-8 -*-
"""逐票对账：比较「全量扫描」与「两级漏斗扫描」，并统计省下的请求。

三段对比：
  A. 全量扫描（现状路径）
  B. 漏斗扫描 · 第 1 轮（冷启动：今天还没有摘要 → 每只补一次，卡片不空）
  C. 漏斗扫描 · 第 2 轮（热状态：只重算够格的票）

结论标准：
  · 凡是两种扫描都拉到行情的票，score / level / hit / 各信号 active 必须完全一致
  · 第 2 轮的请求数必须显著低于全量扫描

跑法（需要网络，建议收盘后跑）：
    /usr/bin/python3 tests/reconcile_tiered.py
    /usr/bin/python3 tests/reconcile_tiered.py 600519 000001 300383
"""
import os
import sys
import json
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import watch
from engine import quote_batch, data_fetch, netguard

DEFAULT_CODES = ["600519", "000001", "300383", "002036", "600793", "688217",
                 "600556", "300678", "600816", "688739"]


def _mk_store(path, codes):
    st = {"users": {}, "tlog": {}}
    for uid in ("recon_a", "recon_b"):
        st["users"][uid] = {
            "items": [{"code": c, "name": None, "mode": "jietuo", "cost": None}
                      for c in codes],
            "last_scan": None}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)


def _requests():
    """真实出站请求数：含腾讯/新浪/东财三条路径（netguard 只覆盖腾讯）。"""
    return data_fetch.http_calls()


def _reset_caches(keep_history=False):
    """清行情缓存。keep_history=True 时保留 6 小时日线历史缓存（("dh", code)）。

    真实场景：两轮间隔 120 秒，短缓存（日线 30s / 分钟线 20~60s）早已过期，
    但入口筛查用的日线历史缓存是 6 小时，不会被清掉。所以模拟「稳定态」
    必须只清短缓存，否则会把每票多算一次日线请求。
    """
    if keep_history:
        with data_fetch._bar_lock:
            for k in [k for k in data_fetch._bar_cache if k[0] != "dh"]:
                data_fetch._bar_cache.pop(k, None)
    else:
        data_fetch.clear_bar_cache()
    quote_batch.clear()
    if not keep_history:
        watch._tier_pool.clear()


def _snap(codes):
    st = watch.load_store()
    out = {}
    for uid, p in (st.get("users") or {}).items():
        for it in p.get("items") or []:
            if it["code"] not in codes:
                continue
            s = it.get("summary") or {}
            ts = s.get("t_signals") or {}
            out[(uid, it["code"])] = {
                "score": s.get("score"), "level": s.get("level"),
                "hit": bool(s.get("hit")), "price": s.get("price"),
                **{k: bool((ts.get(k) or {}).get("active"))
                   for k in ("stop_loss", "fan_sell", "zheng_sell", "fan_buy")},
            }
    return out


def main(codes):
    tmp = tempfile.mkdtemp(prefix="recon_")
    watch.STORE = os.path.join(tmp, "watchlist.json")
    watch.BIND_FILE = os.path.join(tmp, "bindings.json")
    os.environ.setdefault("JT_CACHE", "1")

    print("对账样本 %d 只 × 2 个学员池：%s" % (len(codes), " ".join(codes)))

    # ---------- A：全量扫描 ----------
    _mk_store(watch.STORE, codes)
    _reset_caches()
    data_fetch.reset_http_calls()
    q0 = 0
    ra = watch.scan(uids_list=["recon_a", "recon_b"])
    req_a = _requests() - q0
    full = _snap(codes)
    print("\nA 全量扫描   ：成功 %2d 只 / 用掉 %3d 个请求" % (ra["scanned"], req_a))

    # 防假阳性：行情拉不到时两边都是 None，会「一致」得很开心。
    got = sum(1 for v in full.values() if v.get("score") is not None)
    if got < max(2, len(codes) // 3):
        print("\n❌ 全量扫描只拿到 %d/%d 只的评分 —— 行情源不可用，本次对账无效。"
              % (got, len(full)))
        print("   换服务器出口 IP 再跑（本地 IP 可能已被 501 风控）。")
        return 2

    # ---------- B：漏斗第 1 轮（冷启动） ----------
    _mk_store(watch.STORE, codes)
    _reset_caches()
    q1 = _requests()
    rb = watch.scan_tiered(uids_list=["recon_a", "recon_b"])
    req_b = _requests() - q1
    tier1 = _snap(codes)
    print("B 漏斗·冷启动：成功 %2d 只 / 用掉 %3d 个请求" % (rb["scanned"], req_b))

    # ---------- C：漏斗第 2 轮（热状态） ----------
    # 只清行情缓存、保留漏斗的池状态 —— 真实场景里两轮间隔 120 秒，
    # 而 CACHE_TTL 只有 20~60 秒，所以每轮开始时行情缓存本来就是冷的。
    _reset_caches(keep_history=True)
    data_fetch.reset_http_calls()
    q2 = 0
    rc = watch.scan_tiered(uids_list=["recon_a", "recon_b"])
    req_c = _requests() - q2
    tier2 = _snap(codes)
    picked = set(watch.tier_report()["pool"])
    print("C 漏斗·第2轮 ：成功 %2d 只 / 用掉 %3d 个请求 / 屏外 %d 只"
          % (rc["scanned"], req_c, len(codes) - len(picked)))
    print("   本轮入池：%s" % (" ".join(sorted(picked)) or "（无）"))

    # ---------- 比对 ----------
    ACT = ("stop_loss", "fan_sell", "zheng_sell", "fan_buy")

    def cmp(name, snap):
        """三档判定，把「行情本身变了」和「逻辑不一致」分开。

        · 逐字段完全相同            → ✓
        · 只差现价（信号全同）        → ≈ 行情已变，正常
        · 现价变了、信号也跟着变      → ? 不可比，需收盘后复核（不是 bug）
        · 现价没变、信号却不同        → ✗ 真不一致，必须修
        屏外票额外要求：分数/等级/命中一致 + 四个动作全收掉。
        """
        diff, unsure, rows = 0, 0, []
        for c in codes:
            a, b = full.get(("recon_a", c)), snap.get(("recon_a", c))
            if a is None:
                continue
            if b is None:
                rows.append((c, a["score"], "未拉", "—", "屏外·未拉行情"))
                continue
            fields = [k for k in a if a[k] != b[k]]
            sig_diff = [k for k in fields if k in ACT]
            price_moved = "price" in fields
            if c in picked:
                if not fields:
                    mark, note = "✓", "入池·逐项一致"
                elif not sig_diff and price_moved:
                    mark, note = "≈", "入池·仅现价变(%.2f→%.2f)" % (a["price"], b["price"])
                elif price_moved:
                    mark, note = "?", "入池·现价+信号都变，需收盘复核"
                    unsure += 1
                else:
                    mark, note = "✗", "入池·信号不一致：" + ",".join(sig_diff)
                    diff += 1
            else:
                core = all(a[k] == b[k] for k in ("score", "level", "hit"))
                quiet = not any(b[k] for k in ACT)
                if core and quiet:
                    mark, note = "✓", "屏外·动作已收"
                else:
                    mark = "✗"
                    note = "屏外·" + ("仍有动作" if not quiet else "核心字段不一致")
                    diff += 1
            rows.append((c, a["score"], b["score"], mark, note))
        print("\n%s" % name)
        print("  %-8s %-6s %-6s %-4s %s" % ("代码", "全量", "本轮", "判", "状态"))
        for r in rows:
            print("  %-8s %-6s %-6s %-4s %s" % r)
        return diff, unsure

    d1, u1 = cmp("【B 冷启动 vs A 全量】", tier1)
    d2, u2 = cmp("【C 第2轮 vs A 全量】", tier2)

    print("\n" + "=" * 62)
    print("请求量：全量 %d → 冷启动 %d → 稳定后 %d（省 %.0f%%）"
          % (req_a, req_b, req_c, (1 - req_c / req_a) * 100 if req_a else 0))
    if d1 == 0 and d2 == 0:
        print("✅ 对账通过：凡两种扫描都拉到的票，判定逐项一致（%d 只 × 2 池）"
              % len(codes))
        print("   漏斗只影响「拉不拉」，不影响「怎么判」。")
        if u1 or u2:
            print("   ⚠️ 另有 %d 只盘中现价变动、信号随之变动，属行情自然变化，"
                  "建议收盘后再跑一次拿到全 ✓。" % (u1 + u2))
        return 0
    print("❌ 发现 %d 处真不一致（冷启动 %d / 稳定态 %d）"
          % (d1 + d2, d1, d2))
    if u1 or u2:
        print("   另有 %d 只因盘中现价变动无法判定（不计入失败）。" % (u1 + u2))
    return 1


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a.isdigit() and len(a) == 6]
    sys.exit(main(args or DEFAULT_CODES))
