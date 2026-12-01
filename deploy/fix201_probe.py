# -*- coding: utf-8 -*-
"""SSH 进 192.0.2.201 的 iDRAC，读取 DNS/网络配置（只读，确认 rDNS 根因）。"""
import paramiko, sys

HOST = "192.0.2.201"
USER = "root"
PWD = "YOUR_BMC_PASSWORD"

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
try:
    c.connect(HOST, port=22, username=USER, password=PWD,
              timeout=90, banner_timeout=90, auth_timeout=90)
except Exception as e:
    print("CONN_FAIL:", repr(e))
    sys.exit(1)

def run(cmd):
    stdin, stdout, stderr = c.exec_command(cmd, timeout=90)
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    print("### %s" % cmd)
    print(out)
    if err.strip():
        print("[err]", err)

for grp in ("cfgDNSServer", "cfgLanNetworking", "cfgOOBSnmp"):
    try:
        run("racadm getconfig -g %s" % grp)
    except Exception as e:
        print("RUN_FAIL %s:" % grp, repr(e))
c.close()
print("DONE")
