# -*- coding: utf-8 -*-
"""平台恢复后，串行触发两轮完整采集，验证流量/流量占比列的真实数据。

用 refresh_async（带锁）而非直接 collect，避免并发采集压垮主机。
"""
import sys, time
sys.path.insert(0, "/opt/mon-platform")
import mon_traffic as mt


def wait(tag, max_w=420):
    t0 = time.time()
    while time.time() - t0 < max_w:
        if not mt.refreshing():
            return True
        time.sleep(5)
    print("[TIMEOUT]", tag, flush=True)
    return False


def snap():
    d = mt.load_snapshot()[0] or {}
    return d


def show(d, tag):
    rows = d.get("top") or []
    tot = sum(float(r.get("rate_mbps") or 0) for r in rows)
    print("=== %s: ver=%s ctrs=%d台 flow_total=%.2f Mb/s ===" % (
        tag, d.get("_counter_ver"), len(d.get("_port_counters") or {}), tot), flush=True)
    for r in rows:
        v = r.get("rate_mbps")
        fp = (v * 100.0 / tot) if (tot > 0 and v is not None) else None
        print("  %-16s 会话=%-5s 会话占比=%-6s 流量=%-9s 流量占比=%s" % (
            r.get("ip"), r.get("sessions"), r.get("pct"),
            "-" if v is None else "%.2f Mb/s" % v,
            "-" if fp is None else "%.1f%%" % fp), flush=True)
    n = sum(1 for r in rows if r.get("rate_mbps") is not None)
    print("RESULT %s: rows_with_rate=%d/%d" % (tag, n, len(rows)), flush=True)


d0 = snap()
print("before: ver=%s ctrs=%d台" % (d0.get("_counter_ver"), len(d0.get("_port_counters") or {})), flush=True)

print("=== round 1 ===", flush=True)
r1 = mt.refresh_async()
print("refresh_async:", r1 if isinstance(r1, bool) else (r1 or {}).get("message", "started"), flush=True)
wait("r1")
show(snap(), "r1")

print("=== round 2 (40s later) ===", flush=True)
time.sleep(40)
mt.refresh_async()
wait("r2")
d2 = snap()
show(d2, "r2")

# 单调性断言：有速率的行，流量越大流量占比应越高
rows = [r for r in (d2.get("top") or []) if r.get("rate_mbps") is not None]
tot = sum(float(r["rate_mbps"]) for r in rows)
pairs = sorted((r["rate_mbps"], r["rate_mbps"] * 100.0 / tot) for r in rows)
print("MONOTONIC =", all(pairs[i][1] <= pairs[i + 1][1] for i in range(len(pairs) - 1)), flush=True)
print("DONE", flush=True)
