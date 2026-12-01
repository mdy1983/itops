# -*- coding: utf-8 -*-
"""平台恢复后的一键部署：把 patch_arp_pct.py 投递到 161.200 执行并重启 mon-platform。

用法（本机）：
    MON_PWD='xxx' python deploy/deploy_arp_pct.py
前提：161.200 的 SSH 已恢复（脚本会先探测，不通则明确报错、不改动任何文件）。
"""
import base64
import io
import os
import sys

for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(k, None)
import paramiko  # noqa: E402

HOST = os.environ.get("MON_HOST", "192.0.2.200")
PWD = os.environ.get("MON_PWD", "")
PATCH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "patch_arp_pct.py")

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
try:
    c.connect(HOST, username="root", password=PWD, timeout=20,
              banner_timeout=25, auth_timeout=20)
except Exception as e:
    print("SSH 仍不可用（%r），未做任何改动。等平台恢复后再跑本脚本。" % e)
    sys.exit(3)


def run(cmd, timeout=60):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    out = o.read().decode("utf-8", "replace")
    err = e.read().decode("utf-8", "replace")
    print(out.strip())
    if err.strip():
        print("[stderr]", err.strip()[:300])
    return o.channel.recv_exit_status()


print("=== 1) 投递补丁 ===")
b64 = base64.b64encode(io.open(PATCH, "rb").read()).decode()
rc = run("echo %s | base64 -d > /tmp/patch_arp_pct.py && python3 /tmp/patch_arp_pct.py" % b64)
if rc != 0:
    print("补丁执行失败，已中止（未重启服务）。")
    c.close()
    sys.exit(4)

print("=== 2) 重启 mon-platform ===")
run("systemctl restart mon-platform; sleep 4; echo active=$(systemctl is-active mon-platform)")

print("=== 3) 校验关键串 ===")
run("grep -c 'CTR_VER' /opt/mon-platform/mon_traffic.py; "
    "grep -c '流量占比</th>' /opt/mon-platform/app.py; "
    "/opt/mon-platform/venv/bin/python -m py_compile "
    "/opt/mon-platform/mon_traffic.py /opt/mon-platform/app.py && echo py_compile_OK")
c.close()
print("DONE —— 下一轮完整采集后流量列/占比列即生效（首轮无差值显示 -）。")
