# -*- coding: utf-8 -*-
"""回归验证 server_verdict：电池/汇总 Critical 降警告，真故障仍报异常。"""
import sys
sys.path.insert(0, "/opt/mon-platform/tools")
import collect

CASES = [
    ("仅整机汇总 Critical（两台电池现状）", (2, 0, 0, [], [], [], 0, 0, 0)),
    ("电池传感器 Critical", (2, 0, 0, [], [], [("battery", "CMOS Battery", 2)], 0, 0, 0)),
    ("磁盘真故障（必须仍为 bad）", (2, 1, 0, [], [], [], 0, 0, 0)),
    ("内存真故障（必须仍为 bad）", (2, 0, 0, [], [], [], 0, 2, 0)),
    ("传感器非电池 Critical（必须仍为 bad）", (2, 0, 0, [], [], [("temperature", "CPU1", 2)], 0, 0, 0)),
    ("健康 Warning", (1, 0, 0, [], [], [], 0, 0, 0)),
    ("全正常", (0, 0, 0, [], [], [], 0, 0, 0)),
]
ok = True
for name, args in CASES:
    st, detail, wtxt = collect.server_verdict(*args)
    print("%-38s -> status=%-5s detail=%s" % (name, st, detail[:90]), flush=True)
    if name.startswith("仅整机汇总") or name.startswith("电池传感器"):
        ok &= (st == "warn")
    elif "必须仍为 bad" in name:
        ok &= (st == "bad")
print("ALL_ASSERTIONS =", ok, flush=True)
