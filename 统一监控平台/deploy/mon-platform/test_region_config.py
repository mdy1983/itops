# -*- coding: utf-8 -*-
"""区域交换机配置读取回归：fallback / 动态读取 / 损坏兜底。"""
import sys, os, json, types, tempfile
# 本地 Python 3.13 无 telnetlib；服务器 3.9 有。mock 掉便于离线测试。
sys.modules.setdefault("telnetlib", types.ModuleType("telnetlib"))
sys.modules.setdefault("mon_cli", types.ModuleType("mon_cli"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mac_sync as M

PASS = FAIL = 0
def check(name, got, want):
    global PASS, FAIL
    if got == want: PASS += 1; print("  ✅ %s" % name)
    else: FAIL += 1; print("  ❌ %s got=%r want=%r" % (name, got, want))

print("=== 内置默认 ===")
check("A区默认", M.DEFAULT_REGION_SWITCHES["A区有线"], ["198.51.100.15", "198.51.100.16"])
check("C区默认含10", "198.51.100.10" in M.DEFAULT_REGION_SWITCHES["C区有线"], True)

print("\n=== fallback（配置文件不存在）===")
orig = M.REGION_CONF
M.REGION_CONF = os.path.join(os.path.dirname(M.REGION_CONF), "_not_exist_xxx.json")
check("不存在时回退默认", M.get_region_switches(), M.DEFAULT_REGION_SWITCHES)

print("\n=== 动态读取配置文件 ===")
tf = os.path.join(tempfile.gettempdir(), "_test_region_cfg.json")
data = {"A区有线": ["203.0.113.1"], "B区有线": ["203.0.113.2"], "C区有线": ["203.0.113.3", "203.0.113.4"]}
json.dump(data, open(tf, "w", encoding="utf-8"), ensure_ascii=False)
M.REGION_CONF = tf
got = M.get_region_switches()
check("读到新配置", got, data)
check("C区两台", len(got["C区有线"]), 2)

print("\n=== 损坏配置兜底 ===")
open(tf, "w", encoding="utf-8").write("bad json{")
check("损坏时回退默认", M.get_region_switches(), M.DEFAULT_REGION_SWITCHES)

print("\n=== 结构异常兜底 ===")
json.dump(["not", "a", "dict"], open(tf, "w", encoding="utf-8"))
check("非dict回退默认", M.get_region_switches(), M.DEFAULT_REGION_SWITCHES)

if os.path.exists(tf): os.remove(tf)
M.REGION_CONF = orig

print("\n=== 结果: %d PASS, %d FAIL ===" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
