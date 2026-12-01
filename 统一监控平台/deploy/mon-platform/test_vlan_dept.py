# -*- coding: utf-8 -*-
"""按部门分配 VLAN 的单元测试（离线）。

规则：有线 A/B/C 区 → 开发部 150 / 其他部门 149；无线不分配。
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mon_oa as M

M.q = lambda *a, **k: []

PASS = [0]; FAIL = [0]
def check(name, got, want):
    if got == want:
        PASS[0] += 1; print("  PASS  %-48s → %r" % (name, got))
    else:
        FAIL[0] += 1; print("  FAIL  %-48s got=%r want=%r" % (name, got, want))

print("\n[1] 开发部（顶级）→ 150")
for d in ("开发部-开发一部-低代码1组",
          "开发部-开发二部-前端二组",
          "开发部",
          "开发部—开发一部—后端组",
          "开发部/开发一部/测试组"):
    check("%r" % d, M._vlan_by_dept(d), "150")

print("\n[2] 其他部门 → 149")
for d in ("市场部-品牌与产品市场部", "交付部", "人力行政部", "财务部",
          "研发部-算法组",       # 含"发"字但不是开发部
          "开放平台部",          # 含"发"字
          "产品开发部-x组",      # 顶级是"产品开发部"不是"开发部"
          "开发部附属公司",       # 顶级不是精确"开发部"
          ):
    check("%r" % d, M._vlan_by_dept(d), "149")

print("\n[3] 部门缺失 / 无效值 → 149")
for d in ("", None, "None", "null", "无", "  "):
    check("%r" % d, M._vlan_by_dept(d), "149")

print("\n[4] 真实审批单的两条部门")
check("孟昊泽 开发部-开发一部-低代码1组", M._vlan_by_dept("开发部-开发一部-低代码1组"), "150")
check("李俊杰 开发部-开发二部-前端二组", M._vlan_by_dept("开发部-开发二部-前端二组"), "150")

print("\n结果：PASS %d / FAIL %d" % (PASS[0], FAIL[0]))
sys.exit(1 if FAIL[0] else 0)
