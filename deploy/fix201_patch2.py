# -*- coding: utf-8 -*-
"""把 192.0.2.201 所在 bmc-exporter 的 read_timeout 调到 300s，
覆盖该 iDRAC 偶发的分钟级 Redfish 停滞，止住 bmc_up 误判抖动。备份+读回校验。"""
import json, shutil, time

P = "/opt/h3c-monitor/conf/bmc.json"
bak = P + ".bak-rt2-%d" % int(time.time())
shutil.copy(P, bak)
print("备份 ->", bak)
d = json.load(open(P, encoding="utf-8"))
print("old read_timeout:", d.get("read_timeout"))
d["read_timeout"] = 300
json.dump(d, open(P, "w"), indent=2, ensure_ascii=False)
chk = json.load(open(P, encoding="utf-8"))
print("new read_timeout:", chk.get("read_timeout"), " connect_timeout:", chk.get("connect_timeout"))
print("OK" if chk.get("read_timeout") == 300 else "FAIL")
