# -*- coding: utf-8 -*-
"""诊断 161.200 SSH 握手失败：直接读 banner + 长超时重试连接。"""
import os, socket, time
for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(k, None)
import paramiko

HOST = "192.0.2.200"
PWD = os.environ.get("MON_PWD", "")

for i in range(1, 6):
    try:
        s = socket.create_connection((HOST, 22), timeout=10)
        s.settimeout(20)
        banner = s.recv(200)
        s.close()
        print("try %d raw banner: %r" % (i, banner[:80]), flush=True)
    except Exception as e:
        print("try %d raw socket: %r" % (i, e), flush=True)
    try:
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        c.connect(HOST, username="root", password=PWD, timeout=30,
                  banner_timeout=45, auth_timeout=30)
        _, o, e = c.exec_command("echo SSH_OK; uptime", timeout=20)
        print("CONNECTED:", o.read().decode().strip(), flush=True)
        c.close()
        break
    except Exception as e:
        print("try %d ssh: %r" % (i, e), flush=True)
    time.sleep(8)
