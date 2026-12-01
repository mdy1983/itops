# -*- coding: utf-8 -*-
"""回退 .201：当前其 iDRAC 2.50 仅支持旧 TLS，exporter 默认 TLS 握手失败 -> bmc_up=0，
会触发误报「服务器离线」。先移除以避免误告，待固件升级（或 exporter TLS 兼容）后可重新加入。
幂等：不存在则跳过。
"""
import json, os, datetime

P = "/opt/h3c-monitor/conf/bmc.json"
data = json.load(open(P, encoding="utf-8"))
before = len(data["hosts"])
data["hosts"] = [h for h in data["hosts"] if h.get("ip") != "192.0.2.201"]
after = len(data["hosts"])
if after < before:
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = P + ".bak-" + ts
    os.rename(P, bak)
    json.dump(data, open(P, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
    print("REMOVED 192.0.2.201 ; backup=%s ; hosts %d->%d" % (bak, before, after))
else:
    print("NOT_PRESENT skip")
