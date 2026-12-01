#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""直接用 paramiko 把本地文件传到 161.200（不走 shell，规避路径转换）。

用法:
    MON_PWD=xxx python deploy/put2.py <local> <remote>
    MON_PWD=xxx python deploy/put2.py <local> <remote> --exec "命令"
"""
from __future__ import annotations

import os
import sys

for _k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY",
           "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(_k, None)

import paramiko  # noqa: E402


def main():
    args = sys.argv[1:]
    exec_cmd = ""
    if "--exec" in args:
        i = args.index("--exec")
        exec_cmd = args[i + 1] if len(args) > i + 1 else ""
        args = args[:i]
    local, remote = args[0], args[1]
    data = open(local, "rb").read()

    host = os.environ.get("MON_HOST", "192.0.2.200")
    user = os.environ.get("MON_USER", "root")
    pwd = os.environ.get("MON_PWD", "")

    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect(host, username=user, password=pwd, timeout=15,
                banner_timeout=20, auth_timeout=15)
    print("connected to %s" % host)
    sftp = cli.open_sftp()
    try:
        with sftp.open(remote, "wb") as f:
            f.write(data)
        print("uploaded %d bytes -> %s" % (len(data), remote))
    except Exception as e:  # noqa: BLE001
        print("sftp fail:", type(e).__name__, e)
        # 退回 exec + base64
        import base64
        b64 = base64.b64encode(data).decode()
        cmd = "printf '%%s' '%s' | base64 -d > %s && wc -c %s" % (b64, remote, remote)
        _, o, er = cli.exec_command(cmd, timeout=120)
        print(o.read().decode("utf-8", "replace"))
        print(er.read().decode("utf-8", "replace")[:300])
    sftp.close()
    if exec_cmd:
        _, o, er = cli.exec_command(exec_cmd, timeout=180)
        out = o.read().decode("utf-8", "replace")
        err = er.read().decode("utf-8", "replace")
        print(out)
        if err.strip():
            print("[stderr] " + err[:1500])
    cli.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
