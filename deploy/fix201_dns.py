# -*- coding: utf-8 -*-
"""给 192.0.2.201 的 iDRAC 设置可用 DNS（指向网关 192.0.2.254），
使反向 DNS 解析快速失败，消除每次 Redfish 请求卡 17s 的问题。"""
import paramiko, sys, time

HOST, USER, PWD = "192.0.2.201", "root", "YOUR_BMC_PASSWORD"
DNS = "192.0.2.254"

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, port=22, username=USER, password=PWD,
          timeout=90, banner_timeout=90, auth_timeout=90)

def run(cmd):
    i, o, e = c.exec_command(cmd, timeout=90)
    out = o.read().decode("utf-8", "replace")
    err = e.read().decode("utf-8", "replace")
    print("### %s" % cmd)
    print(out)
    if err.strip():
        print("[err]", err)
    return out

run('racadm config -g cfgLanNetworking -o cfgDNSServer1 %s' % DNS)
run('racadm config -g cfgLanNetworking -o cfgDNSServer2 %s' % DNS)
time.sleep(2)
# 确认写入结果
run('racadm getconfig -g cfgLanNetworking | grep -i dnsserver')
c.close()
print("DONE")
