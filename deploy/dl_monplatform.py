# -*- coding: utf-8 -*-
"""从 161.200 下载 mon-platform 源码包到 C:\\ITops。密码走环境变量 MON_PWD。"""
import os, sys, paramiko

for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(k, None)

HOST = os.environ.get("MON_HOST", "192.0.2.200")
USER = os.environ.get("MON_USER", "root")
PWD = os.environ["MON_PWD"]
REMOTE = "/tmp/mon-platform-src-20261013.tar.gz"
LOCAL_DIR = r"C:\ITops"
LOCAL = os.path.join(LOCAL_DIR, "mon-platform-src-20261013.tar.gz")

os.makedirs(LOCAL_DIR, exist_ok=True)
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, username=USER, password=PWD, timeout=30, banner_timeout=30, auth_timeout=30)
sftp = c.open_sftp()
try:
    sftp.get(REMOTE, LOCAL)
    print("DOWNLOADED via sftp.get")
except Exception as e:
    print("sftp.get failed: %r ; fallback chunked read" % e)
    with sftp.open(REMOTE, "rb") as rf, open(LOCAL, "wb") as wf:
        while True:
            chunk = rf.read(32768)
            if not chunk:
                break
            wf.write(chunk)
    print("DOWNLOADED via chunked read")
sftp.close(); c.close()
print("local file:", LOCAL, "size:", os.path.getsize(LOCAL))
