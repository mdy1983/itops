# -*- coding: utf-8 -*-
"""触发两轮完整采集，验证 arp 页「流量」列：第一轮写计数器，第二轮算差值。"""
import sys, time, json
sys.path.insert(0, "/opt/mon-platform")
import mon_traffic as mt


def wait(tag, max_w=420):
    t0 = time.time()
    while time.time() - t0 < max_w:
        if not mt.refreshing():
            return True
        time.sleep(5)
    print("[TIMEOUT]", tag)
    return False


print("=== round 1 ===", flush=True)
mt.refresh_async()
wait("r1")
d1 = mt.load_snapshot()[0]
print("r1 top_rate:", [r.get("rate_mbps") for r in (d1.get("top") or [])][:10], flush=True)
print("r1 _port_counters switches:", len((d1.get("_port_counters") or {})), flush=True)

print("=== round 2 (>=30s later) ===", flush=True)
time.sleep(35)
mt.refresh_async()
wait("r2")
d2 = mt.load_snapshot()[0]
rows = d2.get("top") or []
print("r2 top rows:", flush=True)
for r in rows:
    print("  %-16s rate=%s sessions=%s" % (r.get("ip"), r.get("rate_mbps"), r.get("sessions")), flush=True)
print("r2 _port_counters switches:", len((d2.get("_port_counters") or {})), flush=True)
print("r2 _counter_ts:", d2.get("_counter_ts"), flush=True)
n_rate = sum(1 for r in rows if r.get("rate_mbps") is not None)
print("RESULT rows_with_rate=%d / %d" % (n_rate, len(rows)), flush=True)
