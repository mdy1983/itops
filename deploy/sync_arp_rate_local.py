# -*- coding: utf-8 -*-
"""把线上最新的 mon_traffic.py / app.py 同步到两处本地副本（防回灌覆盖）。"""
import io, os, sys, time
import paramiko

HOST, USER, PWD = "192.0.2.200", "root", os.environ.get("MON_PWD", "")
FILES = ["mon_traffic.py", "app.py"]
DSTS = [
    r"C:\ITops\mon-platform",
    r"C:\Users\YOUR_USER\WorkBuddy\统一监控平台\deploy\mon-platform",
]

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, 22, USER, PWD, timeout=30, banner_timeout=30, auth_timeout=30)
sftp = c.open_sftp()
for fn in FILES:
    remote = "/opt/mon-platform/" + fn
    buf = io.BytesIO()
    sftp.open(remote, "rb").readinto(buf) if False else None
    with sftp.open(remote, "rb") as rf:
        data = rf.read()
    for d in DSTS:
        os.makedirs(d, exist_ok=True)
        bak = os.path.join(d, fn + ".bak-sync-%d" % int(time.time()))
        if os.path.exists(os.path.join(d, fn)):
            with io.open(os.path.join(d, fn), "rb") as f:
                old = f.read()
            with io.open(bak, "wb") as f:
                f.write(old)
        with io.open(os.path.join(d, fn), "wb") as f:
            f.write(data)
        print("[OK] %s -> %s (%d bytes)" % (fn, d, len(data)))
sftp.close()
c.close()
print("DONE")
