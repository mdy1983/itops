# -*- coding: utf-8 -*-
"""把 192.0.2.201（PowerEdge R730xd，iDRAC 203.0.113.50，Redfish 已就绪）加入 bmc.json。
幂等：已存在则跳过。改前先备份。
"""
import json, os, datetime

P = "/opt/h3c-monitor/conf/bmc.json"
data = json.load(open(P, encoding="utf-8"))
hosts = data["hosts"]
ips = [h.get("ip") for h in hosts]

NEW = {
    "ip": "192.0.2.201",
    "host": "192.0.2.201",
    "sn": "CNWS3007B3000P",
    "service_code": "",
    "vendor": "dell",
    "model": "Dell PowerEdge R730xd",
    "role": "业务服务器",
    "location": "服务器机柜",
    "user": "root",
    "pwd": "YOUR_BMC_PASSWORD",
}

if "192.0.2.201" in ips:
    print("ALREADY_PRESENT skip")
else:
    hosts.append(NEW)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = P + ".bak-" + ts
    os.rename(P, bak)
    json.dump(data, open(P, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
    print("ADDED 192.0.2.201 ; backup=%s" % bak)
print("total hosts now:", len(data["hosts"]))
