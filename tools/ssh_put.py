# -*- coding: utf-8 -*-
"""ssh_put.py — 通过 SFTP 上传/下载 161.200 上的文件（自动备份远端旧文件）。

用法：
    MON_PWD=xxx python tools/ssh_put.py put <local> <remote>      # 上传（先备份 .bak-<ts>）
    MON_PWD=xxx python tools/ssh_put.py get <remote> <local>      # 下载

环境变量：MON_HOST(默认 192.0.2.200) / MON_USER(默认 root) / MON_PWD

路径注意事项（Git Bash 坑）：MSYS 会把 /opt/x 转成 C:/Program Files/Git/opt/x，
本脚本已兜底还原；但 **/tmp 是 MSYS 挂载点**（转成 Windows 临时目录）还原不了，
远端路径涉及 /tmp 时请加 `MSYS_NO_PATHCONV=1`（此时本地文件路径要用 Windows 风格）。
"""
from __future__ import annotations

import datetime as dt
import os
import re
import sys

for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(k, None)

import paramiko  # noqa: E402

# Git Bash(MSYS) 会把以 / 开头的参数转成 Windows 路径（/opt/x -> C:/Program Files/Git/opt/x），
# 远程路径就废了（paramiko 报 [Errno 2] No such file）。这里兜底还原；
# 更彻底的做法是运行时加 MSYS_NO_PATHCONV=1。
_LINUX_DIRS = ("/opt/", "/tmp/", "/usr/", "/home/", "/var/", "/etc/", "/srv/", "/root/", "/data/")


def unmsys(p: str) -> str:
    """还原 Git Bash(MSYS) 的路径转换：C:/Program Files/Git/opt/x -> /opt/x。

    注意 /tmp 是 MSYS 的特殊挂载点（会变成 Windows 临时目录），还原不了 ——
    涉及 /tmp 时请在命令前加 MSYS_NO_PATHCONV=1。
    """
    if p and re.match(r"^[A-Za-z]:", p):
        m = re.match(r"^[A-Za-z]:/.*?/Git/", p)
        if m:
            return "/" + p[m.end():]
        at = [p.find(d) for d in _LINUX_DIRS if p.find(d) > 0]
        if at:
            return p[min(at):]
    return p


def main() -> int:
    args = sys.argv[1:]
    if len(args) < 3 or args[0] not in ("put", "get"):
        print("usage: MON_PWD=xxx python tools/ssh_put.py put <local> <remote>")
        print("       MON_PWD=xxx python tools/ssh_put.py get <remote> <local>")
        return 2
    # 只对「远端那一边」做 MSYS 路径还原：本地路径里若含 /data/、/opt/ 之类的
    # 目录名会被误截断（踩过：C:\...\展厅监控\data\x.png -> /data/x.png）
    mode, a, b = args[0], args[1], args[2]
    if mode == "put":
        b = unmsys(b)
    else:
        a = unmsys(a)
    host = os.environ.get("MON_HOST", "192.0.2.200")
    user = os.environ.get("MON_USER", "root")
    pwd = os.environ.get("MON_PWD", "")

    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        cli.connect(host, username=user, password=pwd, timeout=15,
                    banner_timeout=15, auth_timeout=15)
    except Exception as exc:                                   # noqa: BLE001
        print("SSH_CONNECT_FAIL: %s" % exc)
        return 3
    try:
        sftp = cli.open_sftp()
        if mode == "put":
            if not os.path.isfile(a):
                print("LOCAL_NOT_FOUND: %s" % a)
                return 4
            try:
                sftp.stat(b)
                ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
                sftp.rename(b, "%s.bak-%s" % (b, ts))
                print("backup -> %s.bak-%s" % (b, ts))
            except (IOError, OSError):
                pass
            # 用 open('wb') 而不是 sftp.put()：paramiko 5.x 的 put 在部分
            # 服务端上会抛 "No such file"（已实测），open 写更稳。
            with open(a, "rb") as fh:
                data = fh.read()
            with sftp.open(b, "wb") as rf:
                rf.write(data)
            st = sftp.stat(b)
            print("uploaded %s -> %s (%d bytes)" % (a, b, st.st_size))
        else:
            with sftp.open(a, "rb") as rf:
                data = rf.read()
            with open(b, "wb") as fh:
                fh.write(data)
            print("downloaded %s -> %s (%d bytes)" % (a, b, len(data)))
        sftp.close()
        return 0
    except Exception as exc:                                   # noqa: BLE001
        import traceback
        traceback.print_exc()
        print("FAIL: %s" % exc)
        return 5
    finally:
        cli.close()


if __name__ == "__main__":
    sys.exit(main())
