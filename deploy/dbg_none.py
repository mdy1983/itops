# -*- coding: utf-8 -*-
"""查 None 速率行的定位状态 + 缓存计数器确认。"""
import sys
sys.path.insert(0, "/opt/mon-platform")
import mon_traffic as mt

d = mt.load_snapshot()[0]
for r in (d.get("top") or []):
    if r.get("rate_mbps") is None:
        print(r["ip"], "wifi=", r.get("wifi"), "sw=", r.get("sw"), "mac=", r.get("mac"))
print("cache _port_counters:", len(d.get("_port_counters") or {}), "switches;",
      "_counter_ts:", d.get("_counter_ts"))
