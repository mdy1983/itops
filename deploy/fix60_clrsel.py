# -*- coding: utf-8 -*-
"""清除 192.0.2.60 iDRAC 的 SEL（已完整备份到 /tmp/60_sel_*.txt），
验证 System/Chassis 汇总健康是否随之恢复，以判定是 SEL 闭锁还是在线硬件故障。"""
import paramiko, time, sys

HOST, USER, PWD = "192.0.2.60", "root", "YOUR_BMC_PASSWORD"
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, 22, username=USER, password=PWD, timeout=30, banner_timeout=30, auth_timeout=30)

def run(cmd, t=90):
    i, o, e = c.exec_command(cmd, timeout=t)
    return o.read().decode("utf-8", "replace")

before = run("racadm getsel | grep -c '^Record'")
print("清除前 SEL 记录数:", before.strip(), flush=True)
print("clrsel ->", run("racadm clrsel").strip(), flush=True)
time.sleep(3)
after = run("racadm getsel | grep -c '^Record'")
print("清除后 SEL 记录数:", after.strip(), flush=True)
# 清后立即看系统健康汇总(部分固件 clrsel 后即时刷新)
si = run("racadm getsysinfo")
for ln in si.splitlines():
    if any(k in ln.lower() for k in ("health", "rollup", "overall")):
        print("SYSINFO>", ln.strip(), flush=True)
c.close()
print("DONE", flush=True)
