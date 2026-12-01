# -*- coding: utf-8 -*-
"""Redis 恢复后，真实两轮同步采集验证流量/流量占比，并确认快照落盘 ver=2。"""
import sys, time
sys.path.insert(0, "/opt/mon-platform")
import mon_traffic as mt


def one(tag):
    for attempt in range(6):
        d = mt.refresh_blocking()
        if not (d or {}).get("skipped"):
            return d
        print("%s: 采集锁被占用，10s 后重试" % tag, flush=True)
        time.sleep(10)
    return {}


def show(d, tag):
    rows = d.get("top") or []
    tot = sum(float(r.get("rate_mbps") or 0) for r in rows)
    print("=== %s: ver=%s ctrs=%d台 ts=%s flow_total=%.2f Mb/s ===" % (
        tag, d.get("_counter_ver"), len(d.get("_port_counters") or {}),
        d.get("ts"), tot), flush=True)
    for r in rows:
        v = r.get("rate_mbps")
        fp = (v * 100.0 / tot) if (tot > 0 and v is not None) else None
        print("  %-16s 会话=%-5s 会话占比=%-6s 流量=%-9s 流量占比=%s" % (
            r.get("ip"), r.get("sessions"), r.get("pct"),
            "-" if v is None else "%.2f Mb/s" % v,
            "-" if fp is None else "%.1f%%" % fp), flush=True)
    print("RESULT %s: rows_with_rate=%d/%d" % (
        tag, sum(1 for r in rows if r.get("rate_mbps") is not None), len(rows)), flush=True)


print("redis:", bool(mt._redis()), flush=True)
d1 = one("r1")
show(d1, "r1")

print("=== 等 40s 后第二轮 ===", flush=True)
time.sleep(40)
d2 = one("r2")
show(d2, "r2")

snap = mt.load_snapshot()[0] or {}
print("SNAPSHOT ver=%s ctrs=%d台 ts=%s" % (
    snap.get("_counter_ver"), len(snap.get("_port_counters") or {}), snap.get("ts")), flush=True)

rows = [r for r in (d2.get("top") or []) if r.get("rate_mbps") is not None]
tot = sum(float(r["rate_mbps"]) for r in rows) or 1
pairs = sorted((r["rate_mbps"], r["rate_mbps"] * 100.0 / tot) for r in rows)
print("MONOTONIC =", all(pairs[i][1] <= pairs[i + 1][1] for i in range(len(pairs) - 1)), flush=True)
print("DONE", flush=True)
