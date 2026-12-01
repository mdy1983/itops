# -*- coding: utf-8 -*-
"""验证 arp 页表格行按流量降序，且表头/文案已改为流量排名。"""
import sys, re
sys.path.insert(0, "/opt/mon-platform")
import mon_traffic as mt
import app as A

d, age = mt.read_cache()
top = d.get("top") or []
rate = {r["ip"]: r.get("rate_mbps") for r in top}
print("cache top count:", len(top))
html = A._arp_inner(d, age or 0)
ips = re.findall(r"<td class='mono'>([0-9.]+)<div", html)
print("html row order:", ips)
seq = [float(rate.get(ip) or 0) for ip in ips]
print("rates in html order:", ["%.2f" % v for v in seq])
print("DESC =", all(seq[i] >= seq[i + 1] for i in range(len(seq) - 1)))
for key in ("流量 ↓", "按「流量」从高到低排序", "流量相同时作为次排序依据"):
    print("key %-24s -> %s" % (key, key in html))
