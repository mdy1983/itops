# -*- coding: utf-8 -*-
"""探测防火墙支持哪些 per-IP 流量/速率命令，为 arp 页加"每秒流量 Mb/s"找数据源。"""
import sys, re
sys.path.insert(0, "/opt/mon-platform")
import mon_traffic as mt

CMDS = [
    'display counters rate inbound interface',
    'display session table ipv4 source 192.0.2.60 verbose | include "IP/port:"',
    'display session ipv4 source 192.0.2.60 verbose',
    'display qos policy interface',
    'display connection verbose',
    'display ip netstream cache',
]
for c in CMDS:
    print("=" * 20, "CMD:", c)
    try:
        out = mt.mon_cli.exec_commands(mt.FIREWALL, [c], "view") or ""
    except Exception as e:
        print("ERR:", repr(e)); continue
    out = out.strip()
    print("len=%d" % len(out))
    print("\n".join(out.splitlines()[:25]))
    print()
