# -*- coding: utf-8 -*-
"""只读：确认 192.0.2.60 当前 System/Chassis 健康汇总与 CMOS/PERC 电池、PSU 当前状态，
判定把健康钉在 Critical 的当前真实故障项。"""
import paramiko, sys

HOST, USER, PWD = "192.0.2.60", "root", "YOUR_BMC_PASSWORD"
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, 22, username=USER, password=PWD, timeout=30, banner_timeout=30, auth_timeout=30)

def run(cmd, t=60):
    i, o, e = c.exec_command(cmd, timeout=t)
    return o.read().decode("utf-8", "replace") + (("\n[err]" + e.read().decode("utf-8","replace")) if e else "")

print("=== getsysinfo: 健康/电池/电源 ===", flush=True)
info = run("racadm getsysinfo")
for ln in info.splitlines():
    l = ln.lower()
    if any(k in l for k in ("health", "battery", "cmos", "redundan", "power suppl", "perc", "rollup")):
        print("  ", ln.strip(), flush=True)

print("\n=== 当前电池/健康(racadm get) ===", flush=True)
for cmd in ("racadm get System.Health", "racadm get chassis.Health",
            "racadm get BIOS.BiosBootSettings", "racadm storage get batteries"):
    out = run(cmd)
    if "ERROR" not in out and "Invalid" not in out and out.strip():
        print("[%s]\n%s" % (cmd, out.strip()), flush=True)

c.close()
print("DONE", flush=True)
