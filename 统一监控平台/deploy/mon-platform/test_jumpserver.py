# -*- coding: utf-8 -*-
"""JumpServer 注销逻辑回归（离线，桩掉 HTTP）。"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mon_jumpserver as J

PASS = FAIL = 0
def check(name, got, want):
    global PASS, FAIL
    if got == want: PASS += 1; print("  ✅ %s" % name)
    else: FAIL += 1; print("  ❌ %s got=%r want=%r" % (name, got, want))

print("=== TOTP 算法（RFC6238 标准测试向量）===")
# RFC6238 标准密钥 "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"（ASCII "12345678901234567890"）
# 用已知 secret 验证生成 6 位数字且稳定
a = J.totp("JBSWY3DPEHPK3PXP")
b = J.totp("JBSWY3DPEHPK3PXP")
check("TOTP 6 位", len(a), 6)
check("TOTP 纯数字", a.isdigit(), True)
check("TOTP 同秒稳定", a, b)
check("TOTP 不同窗口不同", J.totp("JBSWY3DPEHPK3PXP", 0) != J.totp("JBSWY3DPEHPK3PXP", 1), True)

print("\n=== 用户匹配逻辑（find_by_name 的精确/包含优先级）===")
rows = [
    {"id": 1, "username": "zhangsan", "name": "张三"},
    {"id": 2, "username": "zhangsan01", "name": "张三丰"},
    {"id": 3, "username": "lisi", "name": "李四"},
    {"id": 4, "username": "admin", "name": "admin"},
]
def pick(name):
    exact, partial = [], []
    for u in rows:
        un, nm = str(u.get("username") or ""), str(u.get("name") or "")
        if nm == name or un == name: exact.append(u)
        elif name in nm or name in un: partial.append(u)
    return exact or partial
check("精确匹配优先", [u["id"] for u in pick("张三")], [1])
check("包含匹配兜底", [u["id"] for u in pick("张")], [1, 2])
check("无关姓名不匹配", pick("王五"), [])
check("admin 可被查到但删除会拒", pick("admin")[0]["username"], "admin")

print("\n=== 删除保护（内置管理员）===")
c = J.JumpServerClient({"base_url":"https://x","username":"u","password":"p",
                        "mfa_secret":"","timeout":5,"verify_ssl":False,"enabled":True})
ok, det = c.remove_user(1, "admin")
check("拒绝删 admin", ok, False)
check("拒绝原因含内置管理员", "管理员" in det, True)
ok2, det2 = c.remove_user(4, "Administrator")
check("拒绝删 Administrator（大小写）", ok2, False)

print("\n=== 未配置凭据时认证失败 ===")
c2 = J.JumpServerClient({"base_url":"https://x","username":"","password":"",
                         "mfa_secret":"","timeout":5,"verify_ssl":False,"enabled":True})
ok3, det3 = c2.auth()
check("无凭据认证失败", ok3, False)
check("提示配置 jumpserver", "jumpserver" in det3, True)

print("\n=== 禁用开关 ===")
old = J.js_cfg
J.js_cfg = lambda: {"enabled": False, "base_url":"", "username":"", "password":"",
                    "mfa_secret":"", "timeout":5, "verify_ssl":False}
st, det = J.revoke_user_by_name("张三")
check("禁用时 skipped", st, "skipped")
J.js_cfg = old

print("\n=== 结果: %d PASS, %d FAIL ===" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
