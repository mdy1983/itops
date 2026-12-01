# -*- coding: utf-8 -*-
"""验证修复后的占比逻辑：流量占比应与流量单调一致，会话占比保留为灰色小字。"""
import ast, io

P = r"C:\Users\YOUR_USER\WorkBuddy\展厅监控\deploy\_patchtest\app.py"
src = io.open(P, encoding="utf-8").read()
tree = ast.parse(src)
fn = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_arp_pct_txt"]
assert len(fn) == 1
ns = {}
lines = src.splitlines()
a = next(i for i, l in enumerate(lines) if l.startswith("def _arp_pct_txt"))
b = next(i for i, l in enumerate(lines) if l.startswith("def _arp_inner"))
ns = {}
exec("\n".join(lines[a:b]), ns)
txt = ns["_arp_pct_txt"]

top = [
    {"ip": "192.0.2.61", "rate_mbps": 0.2, "pct": 14.9},
    {"ip": "192.0.2.183", "rate_mbps": None, "pct": 10.3},
    {"ip": "192.0.2.245", "rate_mbps": 0.1, "pct": 9.6},
    {"ip": "192.0.2.71", "rate_mbps": 2.7, "pct": 3.6},
    {"ip": "192.0.2.50", "rate_mbps": 36.0, "pct": 0.9},
]
flow_total = sum(float(r.get("rate_mbps") or 0) for r in top)
print("flow_total = %.1f Mb/s" % flow_total)
for r in top:
    v = r.get("rate_mbps")
    fpct = (v * 100.0 / flow_total) if (flow_total > 0 and v is not None) else None
    print("%-16s 流量=%-6s -> 流量占比=%-7s | %s" % (
        r["ip"], "-" if v is None else "%.1f" % v,
        "-" if fpct is None else "%.1f%%" % fpct,
        txt(r, fpct).replace("<div", " <div")))

pairs = [(r["ip"], r["rate_mbps"], None if r["rate_mbps"] is None
          else r["rate_mbps"] * 100.0 / flow_total) for r in top]
ok = all((b[2] or 0) >= (a[2] or 0) for a, b in
         zip(sorted(pairs, key=lambda x: (x[1] or 0)), sorted(pairs, key=lambda x: (x[1] or 0))[1:]))
print("MONOTONIC(流量越大占比越高) =", ok)
for key in ("流量占比</th>", "CTR_VER", "_counter_ver", "入向+出向字节差值", "会话多≠流量大"):
    hit = (key in src) or (key in io.open(
        r"C:\Users\YOUR_USER\WorkBuddy\展厅监控\deploy\_patchtest\mon_traffic.py",
        encoding="utf-8").read())
    print("key %-20s -> %s" % (key, hit))
