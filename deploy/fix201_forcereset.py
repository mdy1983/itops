# -*- coding: utf-8 -*-
"""192.0.2.201 iDRAC 第2步：硬重启管理控制器（racadm racreset hard）。
仅重启 iDRAC，不影响主机（iDRAC 为 Dedicated 网卡）。"""
import paramiko, sys, time

HOST, USER, PWD = "192.0.2.201", "root", "YOUR_BMC_PASSWORD"
print("connecting...", flush=True)
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
try:
    c.connect(HOST, port=22, username=USER, password=PWD,
              timeout=120, banner_timeout=120, auth_timeout=120)
except Exception as e:
    print("CONN_FAIL:", repr(e), flush=True)
    sys.exit(1)
print("CONNECT_OK, issuing: racadm racreset hard", flush=True)
try:
    i, o, e = c.exec_command("racadm racreset hard", timeout=30)
    print(o.read().decode("utf-8", "replace"), flush=True)
    err = e.read().decode("utf-8", "replace")
    if err.strip():
        print("[err]", err.strip(), flush=True)
except Exception as ex:
    # 硬重启会立即断开连接，读取异常属正常
    print("[EXC during read - expected for hard reset]", repr(ex), flush=True)
try:
    c.close()
except Exception:
    pass
print("DONE", flush=True)
