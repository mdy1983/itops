#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把平台侧本次改动同步到本地两处源码副本（防回灌覆盖）。"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import paramiko

HOST = "192.0.2.200"
USER = "root"
PWD = os.environ.get("MON_PWD", "")
STAMP = int(time.time())
PAIRS = [
    ("/opt/mon-platform/conf/config.json", "conf/config.json"),
    ("/opt/mon-platform/mon_alert.py", "mon_alert.py"),
]
ROOTS = [
    Path("C:/ITops/mon-platform"),
    Path("C:/Users/YOUR_USER/WorkBuddy/统一监控平台/deploy/mon-platform"),
]


def main() -> int:
    if not PWD:
        raise RuntimeError("缺少 MON_PWD 环境变量")
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect(HOST, 22, USER, PWD, timeout=20, banner_timeout=30, auth_timeout=30)
    sftp = cli.open_sftp()
    for remote, rel in PAIRS:
        with sftp.open(remote, "rb") as f:
            data = f.read()
        for root in ROOTS:
            dst = root / rel
            if not dst.parent.exists():
                print("[SKIP]", dst)
                continue
            shutil.copy2(dst, dst.with_name(dst.name + ".bak-ackresult-%d" % STAMP))
            dst.write_bytes(data)          # 保留线上 LF，不引入 CRLF
            chk = dst.read_bytes()
            assert chk == data, "落盘不一致：" + str(dst)
            print("[OK]", dst, len(data), "bytes")
    sftp.close()
    cli.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
