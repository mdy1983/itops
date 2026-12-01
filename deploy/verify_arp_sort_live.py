# -*- coding: utf-8 -*-
"""触发一轮真实采集，验证采集层已按流量降序取 TOP10 并刷新口径文案。"""
import sys, time
sys.path.insert(0, "/opt/mon-platform")
import mon_traffic as mt

d = {}
for attempt in range(6):
    d = mt.refresh_blocking()
    if not (d or {}).get("skipped"):
        break
    print("锁占用，10s 后重试", flush=True)
    time.sleep(10)

rows = d.get("top") or []
print("ts:", d.get("ts"), "skipped:", d.get("skipped"), flush=True)
print("note:", d.get("note"), flush=True)
seq = []
for i, r in enumerate(rows, 1):
    v = r.get("rate_mbps")
    seq.append(float(v or 0))
    print("  %2d %-16s 流量=%-9s 会话=%-5s 会话占比=%s" % (
        i, r.get("ip"), "-" if v is None else "%.2f Mb/s" % v,
        r.get("sessions"), r.get("pct")), flush=True)
print("DESC =", all(seq[i] >= seq[i + 1] for i in range(len(seq) - 1)), flush=True)
snap = mt.load_snapshot()[0] or {}
print("SNAPSHOT note:", snap.get("note"), flush=True)
print("DONE", flush=True)
