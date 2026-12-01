"""验证 SNI 假设：后端对未知 SNI 是否返回 400。"""
import json
import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(NG["host"], port=int(NG.get("port") or 22), username=NG.get("user"),
          password=NG.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)

CASES = [
    ("SNI=k8s_server (nginx 反代默认行为)", "k8s_server"),
    ("SNI=opengaussmobile.space.com", "opengaussmobile.space.com"),
    ("SNI=opengaussmobile.spaceicloud.com", "opengaussmobile.spaceicloud.com"),
    ("SNI=192.0.2.60 (IP)", "192.0.2.60"),
    ("SNI=opengauss.space.com (后端真实域名)", "opengauss.space.com"),
]
try:
    for name, sni in CASES:
        cmd = ("curl -k -s -o /dev/null -w '%%{http_code}' --max-time 8 "
               "--resolve %s:443:192.0.2.60 https://%s/" % (sni, sni))
        _, o, e = c.exec_command(cmd, timeout=30)
        out = o.read().decode("utf-8", "replace").strip()
        print("  %-44s -> %s" % (name, out or "(空)"), flush=True)

    print(flush=True)
    print("=== 163.50 上 json_access.log 里该域名记录(确认请求到达本机) ===", flush=True)
    _, o, e = c.exec_command("grep -a 'opengaussmobile' /usr/local/nginx/logs/json_access.log 2>/dev/null | tail -4",
                             timeout=40)
    print(o.read().decode("utf-8", "replace")[:1200], flush=True)

    print("=== 本机 443 到底是谁在监听 ===", flush=True)
    _, o, e = c.exec_command("ss -ltnp 2>/dev/null | grep ':443' | head -3; "
                             "ps -ef | grep '[n]ginx' | head -4", timeout=30)
    print(o.read().decode("utf-8", "replace")[:800], flush=True)
finally:
    c.close()
print("SNI_DONE")
