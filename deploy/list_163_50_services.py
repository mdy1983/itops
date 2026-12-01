"""列出 192.0.2.50 上各服务的凭据来源（仅读，不改）。"""
import json

import paramiko

ng = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(ng["host"], port=int(ng.get("port") or 22), username=ng.get("user"),
          password=ng.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)
try:
    for cmd in (
        "ss -ltnp 2>/dev/null | awk 'NR>1{print $4}' | sort -u | head -20",
        "ls -d /usr/local/nginx/virtual/* 2>/dev/null | wc -l",
        "find / -maxdepth 4 -name 'users.json' -path '*filebrowser*' 2>/dev/null | head -3",
        "find / -maxdepth 5 -type d -name 'filebrowser' 2>/dev/null | head -3",
        "ls /opt 2>/dev/null | head -20",
        "grep -rlE 'auth_basic|proxy_pass' /usr/local/nginx/virtual 2>/dev/null | wc -l",
    ):
        _, o, e = c.exec_command(cmd, timeout=30)
        out = o.read().decode("utf-8", "replace").strip()
        print("  $ %s\n    %s" % (cmd, out or "(空)"))
    # File Browser 账号（若存在）
    for cmd in (
        "cat /opt/filebrowser/users.json 2>/dev/null | head -c 400",
        "cat /usr/local/filebrowser/users.json 2>/dev/null | head -c 400",
        "systemctl list-units --all 2>/dev/null | grep -iE 'filebrowser|nginx' | head -5",
    ):
        _, o, e = c.exec_command(cmd, timeout=30)
        out = o.read().decode("utf-8", "replace").strip()
        if out:
            print("  $ %s\n    %s" % (cmd, out[:400]))
finally:
    c.close()
print("DONE")
