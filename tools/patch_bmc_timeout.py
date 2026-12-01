# -*- coding: utf-8 -*-
"""把 bmc.json 顶层 connect_timeout 由 6 调到 15。
原因：iDRAC8 2.50 等老旧固件 TLS 握手极慢（实测 ~11.6s），6s 会被掐断导致 bmc_up=0。
上调到 15s 给足握手余量；正常主机连接 <1s 不受影响，仅不可达主机会多等。
幂等：已 >=15 则跳过。改前备份。
"""
import json, os, datetime

P = "/opt/h3c-monitor/conf/bmc.json"
data = json.load(open(P, encoding="utf-8"))
cur = data.get("connect_timeout", 6)
if cur >= 15:
    print("ALREADY >=15 (cur=%s) skip" % cur)
else:
    data["connect_timeout"] = 15
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = P + ".bak-" + ts
    os.rename(P, bak)
    json.dump(data, open(P, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
    print("connect_timeout %s -> 15 ; backup=%s" % (cur, bak))
