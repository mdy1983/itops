# -*- coding: utf-8 -*-
"""把线上渲染的日报图下载到本地供目视检查。"""
import io, os
import paramiko

HOST, USER, PWD = "192.0.2.200", "root", os.environ.get("MON_PWD", "")
REMOTE = "/tmp/pie3.png"
LOCAL = r"C:\Users\YOUR_USER\WorkBuddy\展厅监控\deploy\_charttest\pie3.png"

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, 22, USER, PWD, timeout=30, banner_timeout=30, auth_timeout=30)
sftp = c.open_sftp()
with sftp.open(REMOTE, "rb") as f:
    data = f.read()
os.makedirs(os.path.dirname(LOCAL), exist_ok=True)
io.open(LOCAL, "wb").write(data)
print("[OK]", LOCAL, len(data), "bytes")
sftp.close()
c.close()
