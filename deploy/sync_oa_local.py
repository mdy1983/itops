"""把线上 app.py / mon_oa.py 同步到两处本地源码副本（用 exec 通道，规避 sftp.open 的 bug）。"""
import base64
import os

import paramiko

HOST = "192.0.2.200"
USER = "root"
PWD = os.environ.get("MON_PWD", "")
REMOTE = "/opt/mon-platform"
TARGETS = [r"C:\ITops\mon-platform",
           r"C:\Users\YOUR_USER\WorkBuddy\统一监控平台\deploy\mon-platform"]
FILES = ["app.py", "mon_oa.py"]

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, port=22, username=USER, password=PWD,
          timeout=30, banner_timeout=60, auth_timeout=60)
try:
    for f in FILES:
        _, stdout, stderr = c.exec_command("base64 -w0 %s/%s" % (REMOTE, f), timeout=180)
        b64 = stdout.read().decode("ascii", "replace").strip()
        err = stderr.read().decode("utf-8", "replace")[:200]
        if not b64:
            print("[FAIL] %s 读取失败: %s" % (f, err))
            continue
        data = base64.b64decode(b64)
        for root in TARGETS:
            if not os.path.isdir(root):
                print("[SKIP] 目录不存在:", root)
                continue
            dst = os.path.join(root, f)
            with open(dst, "wb") as fw:
                fw.write(data)
            print("[OK] %s  (%d bytes)" % (dst, len(data)))
finally:
    c.close()
print("SYNC_DONE")
