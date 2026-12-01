#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上传本地文件到 161.200 并在服务器上执行（base64 直传，规避引号转义）。

用法:
    MON_PWD=xxx python deploy/put_run.py <local_file> <remote_path> [--run "<cmd>"]
"""
from __future__ import annotations

import base64
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SSH_EXEC = os.path.join(HERE, "..", "tools", "ssh_exec.py")


def sh(cmd, timeout=120):
    env = dict(os.environ)
    env["MSYS_NO_PATHCONV"] = "1"
    args = [sys.executable, SSH_EXEC, cmd, "--timeout=%d" % timeout]
    p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=env)
    return (p.stdout or "") + (p.stderr or "")


def main():
    args = sys.argv[1:]
    run_cmd = ""
    if "--run" in args:
        i = args.index("--run")
        run_cmd = args[i + 1] if len(args) > i + 1 else ""
        args = args[:i]
    local, remote = args[0], args[1]
    data = open(local, "rb").read()
    b64 = base64.b64encode(data).decode()
    tmp = "/tmp/_up_%s.b64" % os.path.basename(remote)
    sh("rm -f %s %s.dec" % (tmp, tmp))
    for i in range(0, len(b64), 4000):
        piece = b64[i:i + 4000]
        out = sh("printf '%%s' '%s' >> %s" % (piece, tmp))
        if "FAIL" in out:
            print(out[:600])
            return 2
    sh("base64 -d %s > %s.dec && mv %s.dec %s && chmod 755 %s" % (tmp, tmp, tmp, remote, remote))
    chk = sh("wc -c %s" % remote)
    print(chk.strip()[:200])
    if run_cmd:
        out = sh(run_cmd, timeout=180)
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
