# -*- coding: utf-8 -*-
"""用 bmc.json 里 .60 的真实 host 字典(含凭据)，确定性验证"采集成功即重置计数"。"""
import sys, json
sys.path.insert(0, "/opt/h3c-monitor/tools")
import bmc_exporter as be

conf = json.load(open("/opt/h3c-monitor/conf/bmc.json", encoding="utf-8"))
h = next(x for x in conf["hosts"] if x["ip"] == "192.0.2.60")   # 真实字典，含 user/pwd
col = be.Collector(conf)
col.fail_streak["192.0.2.60"] = 4
print("run_host 前 fail_streak =", col.fail_streak.get("192.0.2.60"))
col.run_host(h)
print("run_host 成功后 fail_streak =", col.fail_streak.get("192.0.2.60"), "(期望 0)")
print("DONE")
