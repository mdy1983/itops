# -*- coding: utf-8 -*-
"""只读 dump 192.0.2.201 iDRAC 的网络/时间/日志/告警相关配置，
定位 Web 服务每请求卡顿是否由不可达的外部目的 IP（NTP/Syslog/告警）引起。"""
import paramiko, sys

HOST, USER, PWD = "192.0.2.201", "root", "YOUR_BMC_PASSWORD"
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, port=22, username=USER, password=PWD,
          timeout=90, banner_timeout=90, auth_timeout=90)

def run(cmd):
    i, o, e = c.exec_command(cmd, timeout=90)
    print("### %s" % cmd)
    print(o.read().decode("utf-8", "replace"))
    err = e.read().decode("utf-8", "replace")
    if err.strip():
        print("[err]", err)

for grp in ("cfgLanNetworking", "cfgNTP", "cfgSyslog", "cfgTraps", "cfgSnmp"):
    try:
        run("racadm getconfig -g %s" % grp)
    except Exception as ex:
        print("RUN_FAIL %s:" % grp, repr(ex))
c.close()
print("DONE")
