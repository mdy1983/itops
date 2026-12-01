"""通用上传：本地文件 -> 远端路径（paramiko sftp.open 直写，规避 put 的 Errno2）。"""
import os
import sys

import paramiko

HOST = os.environ.get("MON_HOST", "192.0.2.200")
USER = os.environ.get("MON_USER", "root")
PWD = os.environ.get("MON_PWD", "")

local, remote = sys.argv[1], sys.argv[2]
data = open(local, "rb").read()
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, port=22, username=USER, password=PWD,
          timeout=30, banner_timeout=60, auth_timeout=60)
try:
    sftp = c.open_sftp()
    try:
        with sftp.open(remote, "wb") as f:
            f.write(data)
    finally:
        sftp.close()
    print("UPLOADED %s -> %s (%d bytes)" % (local, remote, len(data)))
finally:
    c.close()
