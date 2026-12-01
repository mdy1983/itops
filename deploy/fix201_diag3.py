# -*- coding: utf-8 -*-
"""192.0.2.201 iDRAC 第1步诊断：NTP / Syslog / SNMP告警目的（FQDD 语法）。
查找是否存在不可达的外部目的 IP 导致 Web 服务每请求卡顿。后台跑写日志。"""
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
            print("[err]", err.strip(), flush=True)
    except Exception as ex:
        print("[EXC]", repr(ex), flush=True)

run("racadm get iDRAC.Syslog")        # Syslog 目的
run("racadm get iDRAC.NTPConfig")     # NTP 服务器
run("racadm get iDRAC.SNMPAlert")     # SNMP 告警/trap 目的
run("racadm get iDRAC.NIC")           # 网络/ DNS 复核
c.close()
print("\nDONE", flush=True)
