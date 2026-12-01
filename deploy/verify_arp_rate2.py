# -*- coding: utf-8 -*-
"""同步连跑两轮 collect()，直接验证流量列（不经 refresh_async 的锁）。"""
import sys, time
sys.path.insert(0, "/opt/mon-platform")
import mon_traffic as mt

d1 = mt.collect()
print("r1 switches_with_in_oct:", len(d1.get("_port_counters") or {}), flush=True)
print("r1 port_rate sample:", [r.get("rate_mbps") for r in (d1.get("top") or [])][:10], flush=True)

time.sleep(30)
d2 = mt.collect()
rows = d2.get("top") or []
print("r2 rows:", flush=True)
for r in rows:
    print("  %-16s rate=%s sessions=%s" % (r.get("ip"), r.get("rate_mbps"), r.get("sessions")), flush=True)
n = sum(1 for r in rows if r.get("rate_mbps") is not None)
print("RESULT rows_with_rate=%d / %d" % (n, len(rows)), flush=True)
