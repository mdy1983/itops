# -*- coding: utf-8 -*-
"""同步线上 tools/collect.py 到两处本地副本（防回灌覆盖）。"""
import io, os, time
import paramiko

HOST, USER, PWD = "192.0.2.200", "root", os.environ.get("MON_PWD", "")
REMOTE = "/opt/mon-platform/tools/collect.py"
DSTS = [
    r"C:\ITops\mon-platform\tools",
    r"C:\Users\YOUR_USER\WorkBuddy\统一监控平台\deploy\mon-platform\tools",
]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, 22, USER, PWD, timeout=30, banner_timeout=30, auth_timeout=30)
sftp = c.open_sftp()
with sftp.open(REMOTE, "rb") as rf:
    data = rf.read()
for d in DSTS:
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "collect.py")
    if os.path.exists(p):
        io.open(p + ".bak-sync-%d" % int(time.time()), "wb").write(
            io.open(p, "rb").read())
    io.open(p, "wb").write(data)
    print("[OK]", p, len(data))
sftp.close()
c.close()
print("DONE")
