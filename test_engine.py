# -*- coding: utf-8 -*-
import sys, json, time
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from engine.signal_engine import analyze, pack_result

for code in ["600519", "603421"]:
    t0 = time.time()
    try:
        res = analyze(code)
        data = pack_result(res)
        slim = {k: v for k, v in data.items() if k not in ("m5","m15","m1","m30","daily")}
        slim["items_n"] = len(data["items"])
        print(f"=== {code} {data['name']} score={data['score']} level={data['level']} ({time.time()-t0:.1f}s)")
        print(json.dumps(slim, ensure_ascii=False, indent=1)[:1600])
    except Exception as e:
        import traceback; traceback.print_exc()
