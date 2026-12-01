# -*- coding: utf-8 -*-
"""ssh_exec.py — 在 161.200（展厅/平台应用服务器）上执行一条远程命令。

用法（密码走环境变量，不落盘）：
    MON_PWD='xxx' python tools/ssh_exec.py 'ls /opt/exh-monitor/data'
    MON_PWD='xxx' python tools/ssh_exec.py 'systemctl status exh-monitor' --timeout 30

环境变量：MON_HOST(默认 192.0.2.200) / MON_USER(默认 root) / MON_PWD
注意：SSH 前会清掉代理环境变量（本机代理会让握手超时）。
"""
from __future__ import annotations

import os
import sys

for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(k, None)

import paramiko  # noqa: E402


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    cmd = args[0] if args else ""
    if not cmd:
        print("usage: MON_PWD=xxx python tools/ssh_exec.py '<command>'")
        return 2
    host = os.environ.get("MON_HOST", "192.0.2.200")
    user = os.environ.get("MON_USER", "root")
    pwd = os.environ.get("MON_PWD", "")
    timeout = 60
    for a in sys.argv[1:]:
        if a.startswith("--timeout="):
            timeout = int(a.split("=", 1)[1])

    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        cli.connect(host, username=user, password=pwd, timeout=15,
                    banner_timeout=15, auth_timeout=15)
    except Exception as exc:                                   # noqa: BLE001
        print("SSH_CONNECT_FAIL: %s" % exc)
        return 3
    try:
        _, out, err = cli.exec_command(cmd, timeout=timeout)
        so = out.read().decode("utf-8", "replace")
        se = err.read().decode("utf-8", "replace")
        rc = out.channel.recv_exit_status()
        sys.stdout.reconfigure(encoding="utf-8")
        if so:
            print(so, end="" if so.endswith("\n") else "\n")
        if se.strip():
            print("[stderr] %s" % se, end="" if se.endswith("\n") else "\n")
        print("[rc=%d]" % rc)
        return 0
    finally:
        cli.close()


if __name__ == "__main__":
    sys.exit(main())
