#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""写入 /opt/mon-platform/conf/config.json 的 portal 段（幂等）。"""
import io
import json
import os
import sys

for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(k, None)

CONF = "/opt/mon-platform/conf/config.json"
FW_PWD = "YOUR_CORE_SWITCH_PASSWORD"

PLATFORMS = [
    {"id": "fw", "no": "1", "name": "防火墙", "account": "admin", "role": "系统管理员",
     "password": FW_PWD, "url": "https://198.51.100.1", "type": "h3c_web",
     "secure_login": True, "enabled": 1,
     "note": "H3C SecPath F1000-920-AI；Web 登录为 AES 加密 flag，已实现免密跳转"},
    {"id": "core_sw", "no": "1", "name": "核心交换机", "account": "admin", "role": "系统管理员",
     "password": FW_PWD, "url": "https://198.51.100.2", "type": "h3c_web",
     "enabled": 1, "note": "CORE_5520v2；H3C Web（明文口令），已实现免密跳转"},
    {"id": "wlc", "name": "无线控制器", "account": "admin", "role": "系统管理员",
     "password": FW_PWD, "url": "https://192.0.2.251/web/frame/login.html",
     "type": "h3c_web", "enabled": 1, "note": "H3C 无线控制器 Web，已实现免密跳转"},
    {"id": "pve1", "no": "3", "name": "PVE（ARM）", "account": "root@pam", "role": "系统管理员",
     "password": "YOUR_PASSWORD", "url": "https://192.0.2.2:8006", "type": "pve",
     "enabled": 1, "note": "集群 space-pve-arm；通过 /api2/json/access/ticket 免密跳转"},
    {"id": "pve2", "no": "4", "name": "PVE（x86）", "account": "root@pam", "role": "系统管理员",
     "password": "YOUR_PASSWORD", "url": "https://192.0.2.10:8006", "type": "pve",
     "enabled": 1, "note": "集群 space-pve；通过 /api2/json/access/ticket 免密跳转"},
    {"id": "vsphere", "no": "5", "name": "vSphere Client", "account": "administrator@example.com",
     "role": "系统管理员", "password": "sKJMD7#LQ%p3MUAi",
     "url": "https://192.0.2.249", "type": "generic", "enabled": 1,
     "login_url": "https://192.0.2.249/ui/",
     "note": "vCenter 旧版客户端；默认走 SAML SSO，需在登录页切「本地账号」用上面的账号密码登录"},
    {"id": "vsphere_api", "no": "5", "name": "vSphere spaceAPI", "account": "spaceAPI@example.com",
     "role": "", "password": "YOUR_PASSWORD",
     "url": "https://192.0.2.249", "type": "generic", "enabled": 1,
     "login_url": "https://192.0.2.249/ui/",
     "note": "vCenter API 账号，供脚本调用；页面跳转仅供参考"},
    {"id": "saas_jms", "no": "6", "name": "SAAS 堡垒机", "account": "peter", "role": "",
     "password": "YOUR_PASSWORD", "url": "https://control.example.com/", "type": "generic",
     "enabled": 1, "login_url": "https://control.example.com/core/auth/login/",
     "note": "JumpServer，已开启 MFA 登录：跳转登录页后需输入账号密码 + 动态验证码"},
    {"id": "lan_jms", "no": "8", "name": "内网堡垒机", "account": "xiaojun", "role": "",
     "password": "YOUR_PASSWORD", "url": "http://jms.space.com", "type": "generic",
     "enabled": 1, "login_url": "http://jms.space.com/core/auth/login/",
     "note": "JumpServer，已开启 MFA 登录：跳转登录页后需输入账号密码 + 动态验证码"},
]


def main():
    d = json.load(io.open(CONF, encoding="utf-8"))
    d["portal"] = {"platforms": PLATFORMS}
    io.open(CONF, "w", encoding="utf-8").write(json.dumps(d, ensure_ascii=False, indent=2))
    r = json.load(io.open(CONF, encoding="utf-8"))["portal"]["platforms"]
    print("已写入 portal 段，共 %d 个平台：" % len(r))
    for p in r:
        print("  %-12s %-16s %-24s type=%s" % (p["id"], p["name"], p["url"], p["type"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
