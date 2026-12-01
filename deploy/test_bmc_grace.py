# -*- coding: utf-8 -*-
"""功能验证 bmc_exporter 的带去抖判定逻辑（不影响运行中的服务，自建 Collector 实例）。"""
import sys
sys.path.insert(0, "/opt/h3c-monitor/tools")
import bmc_exporter as be

conf = {"read_timeout": 4, "connect_timeout": 3, "down_confirm_cycles": 5}
col = be.Collector(conf)

def probe(ip, cycles):
    h = {"ip": ip, "host": ip, "model": "test", "sn": "t", "vendor": "dell",
         "role": "t", "location": "t"}
    seq = []
    for i in range(1, cycles + 1):
        col.run_host(h)
        fast = col.cache.get(ip, {}).get("fast", [])
        up = next((x.split()[-1] for x in fast if x.startswith("bmc_up")), "?")
        seq.append(up)
    print("   %s -> bmc_up 序列: %s" % (ip, seq))

print("=== A: 192.0.2.254 网关(ping通/无Redfish) 期望 1,1,1,1,0,0 ===")
probe("192.0.2.254", 6)
print("=== B: 192.0.2.250 (预期ping也不通) 期望 0,0 ===")
probe("192.0.2.250", 2)
print("DONE")
