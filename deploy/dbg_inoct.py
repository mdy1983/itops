# -*- coding: utf-8 -*-
"""调试 switch_fdb 的 in_oct 采集。"""
import sys
sys.path.insert(0, "/opt/mon-platform")
import mon_traffic as mt

sws = mt.switch_devices()
print("switches:", [(s["ip"], s.get("code")) for s in sws])
for s in sws[:3]:
    t = mt.switch_fdb(s, set(), set())
    io = t.get("in_oct") or {}
    print("test %s fdb=%d in_oct=%d %s" % (s["ip"], len(t.get("fdb") or {}),
                                           len(io), list(io.items())[:3]))
