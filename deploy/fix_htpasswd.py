"""单独排查并生成 /opt/nginx/conf/.monitoring_htpasswd（多种算法兜底）。"""
import json
import os

import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
USER_N = "monitoring"
PASS = os.environ.get("OA_HTPASS", "Og7mQp2xK9vL4rTb")
PATH = "/opt/nginx/conf/.monitoring_htpasswd"

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(NG["host"], port=int(NG.get("port") or 22), username=NG.get("user"),
          password=NG.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)


def run(cmd, timeout=40):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    return o.read().decode("utf-8", "replace").strip(), e.read().decode("utf-8", "replace").strip()


try:
    print("htpasswd 版本:", run("htpasswd -v 2>&1 | head -1")[0])
    print("openssl:", run("openssl version 2>&1 | head -1")[0])
    print("python3:", run("python3 -V 2>&1 | head -1")[0])

    # 依次尝试：htpasswd 默认 / htpasswd -B / openssl apr1 / openssl sha1
    attempts = [
        "mkdir -p /opt/nginx/conf && htpasswd -c %s %s '%s' 2>&1" % (PATH, USER_N, PASS),
        "mkdir -p /opt/nginx/conf && htpasswd -B -c %s %s '%s' 2>&1" % (PATH, USER_N, PASS),
        "mkdir -p /opt/nginx/conf && printf '%%s:%%s\\n' %s \"$(openssl passwd -apr1 '%s')\" > %s"
        % (USER_N, PASS, PATH),
    ]
    ok = False
    for i, cmd in enumerate(attempts, 1):
        out, err = run(cmd)
        exists = run("test -s %s && echo yes || echo no" % PATH)[0]
        print("尝试%d -> 输出=%s 文件=%s" % (i, (out or err)[:150], exists))
        if exists == "yes":
            ok = True
            break
    if ok:
        run("chmod 600 %s" % PATH)
        content = run("cat %s" % PATH)[0]
        print("最终内容:", content[:120])
        print("文件属性:", run("ls -l %s" % PATH)[0])
    else:
        print("[FAIL] 所有方式均未生成")
finally:
    c.close()
