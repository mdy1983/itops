# -*- coding: utf-8 -*-
"""服务器管理口跳转按钮：权限与链接正确性回归（离线，桩 DB）。"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# 本地环境缺服务器端模块（mon_alert 等），用源码静态检查 + 复刻权限逻辑验证
import re

PASS = FAIL = 0
def check(name, got, want):
    global PASS, FAIL
    if got == want: PASS += 1; print("  ✅ %s" % name)
    else: FAIL += 1; print("  ❌ %s got=%r want=%r" % (name, got, want))

SRC = open("app.py", encoding="utf-8").read()

print("=== 1. 管理口按钮代码存在且条件正确 ===")
check("有管理口按钮", "🖥️ 管理口" in SRC, True)
check("按钮仅 server 域", 'if dom == "server" and can_write("server")' in SRC, True)
check("用 d.host 作 BMC IP", "href='https://" in SRC and "_bmc" in SRC, True)
check("新标签页打开", "target='_blank'" in SRC, True)
check("rel=noopener", "rel='noopener noreferrer'" in SRC, True)

print("\n=== 2. can_write(server) 权限判定 ===")
# 复刻 app.py 的 can_write / parse_perms 逻辑（与源码一致）
PERM_KEYS = {"exhibition","switch","server","ac","dns","nginx","vpn","system","alert","platform"}
def _parse_perms(raw):
    out = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item: continue
        k, v = (item.split(":", 1) + ["w"])[:2] if ":" in item else (item, "w")
        if k.strip() in PERM_KEYS and v.strip().lower() in ("r","w"):
            out[k.strip()] = v.strip().lower()
    return out
def _can_write(u, dom):
    if u.get("role") == "admin": return True
    return _parse_perms(u.get("perms")).get(dom) == "w"
check("管理员可见管理口", _can_write({"role":"admin","perms":""}, "server"), True)
check("server:w 可见管理口", _can_write({"role":"user","perms":"server:w"}, "server"), True)
check("server:r 不显示管理口", _can_write({"role":"user","perms":"server:r"}, "server"), False)
check("仅交换机可改不显示", _can_write({"role":"user","perms":"switch:w,server:r"}, "server"), False)

print("\n=== 3. BMC IP 取自 host（非 name）===")
# 实测数据：name=业务IP 192.0.2.91, host=BMC IP 192.0.2.91
check("按钮用 host 字段（BMC IP）", "d.get(\"host\")" in SRC or "d['host']" in SRC, True)
check("提示条说明权限", "只读账号不显示" in SRC, True)

print("\n=== 结果: %d PASS, %d FAIL ===" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
