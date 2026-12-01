# -*- coding: utf-8 -*-
"""给 /opt/h3c-monitor/conf/bmc.json 顶层加 read_timeout/connect_timeout，
使采集在 iDRAC 响应慢（如 192.0.2.201 需 15~34s）时不误判为 down。
备份原文件，幂等。"""
import json, shutil, os, time

P = "/opt/h3c-monitor/conf/bmc.json"
bak = P + ".bak-rt-%d" % int(time.time())
shutil.copy(P, bak)
print("备份 ->", bak)

d = json.load(open(P, encoding="utf-8"))
old_rt = d.get("read_timeout")
old_ct = d.get("connect_timeout")
d["read_timeout"] = 60
d["connect_timeout"] = 10
json.dump(d, open(P, "w"), indent=2, ensure_ascii=False)
print("read_timeout: %s -> %s" % (old_rt, d["read_timeout"]))
print("connect_timeout: %s -> %s" % (old_ct, d["connect_timeout"]))
print("DONE")
