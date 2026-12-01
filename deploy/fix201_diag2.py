# -*- coding: utf-8 -*-
"""192.0.2.201 iDRAC 深度只读诊断：NTP/Syslog/SNMP告警/IPMI告警/邮件告警/固件版本。
后台跑、写日志，定位 Web 服务每请求卡顿是否由不可达外部目的 IP 引起。"""
import paramiko, sys

HOST, USER, PWD = "192.0.2.201", "root", "YOUR_BMC_PASSWORD"
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
try:
    c.connect(HOST, port=22, username=USER, password=PWD,
          timeout=120, banner_timeout=120, auth_timeout=120)
except Exception as e:
    print("CONN_FAIL:", repr(e), flush=True)
    sys.exit(1)
print("CONNECT_OK", flush=True)

def run(cmd, t=90):
    print("\n### %s" % cmd, flush=True)
    try:
        i, o, e = c.exec_command(cmd, timeout=t)
        print(o.read().decode("utf-8", "replace"), flush=True)
        err = e.read().decode("utf-8", "replace")
        if err.strip():
            print("[err]", err, flush=True)
    except Exception as ex:
        print("[EXC]", repr(ex), flush=True)

# NTP
run("racadm getconfig -g cfgNTP")
run("racadm get iDRAC.NTP")
# Syslog / SNMP traps / IPMI PET / Email alert(SMTP 不可达会卡)
for g in ("cfgSyslog", "cfgTraps", "cfgIpmiPet", "cfgEmailAlert", "cfgRacTuning"):
    run("racadm getconfig -g %s" % g)
# 固件/组件版本
run("racadm getversion", t=90)
run("racadm swinventory", t=90)
c.close()
print("\nDONE", flush=True)
