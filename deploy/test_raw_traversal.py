"""决定性测试：openssl 发原始 ..;/ 请求 + 查 access log 的实际 uri + 校验 if 规则是否在生效配置里。"""
import json
import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(NG["host"], port=int(NG.get("port") or 22), username=NG.get("user"),
          password=NG.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)


def run(cmd, timeout=60):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    return o.read().decode("utf-8", "replace").strip(), e.read().decode("utf-8", "replace").strip()


R = "opengaussmobile.space.com"
try:
    print("=== 1. 生效配置里 if 规则原文 ===")
    out, _ = run("/usr/local/nginx/sbin/nginx -T 2>/dev/null | grep -n -B2 -A3 'request_uri' | head -14")
    print(out[:800])

    print("=== 2. access log 中最近几条该站点的 url 字段 ===")
    out, _ = run("tail -400 /usr/local/nginx/logs/json_access.log 2>/dev/null | "
                 "grep -a 'opengaussmobile' | tail -5 | sed 's/.*\"url\":/url:/' | cut -c1-120")
    print(out[:800])

    print("=== 3. openssl 原始请求 /a/..;/b (绕过 curl 的 URL 规范化) ===")
    cmd = ("printf 'GET /a/..;/b HTTP/1.1\\r\\nHost: %s\\r\\nConnection: close\\r\\n\\r\\n' | "
           "timeout 10 openssl s_client -quiet -connect 203.0.113.1:443 -servername %s 2>/dev/null | head -3"
           % (R, R))
    out, err = run(cmd, timeout=30)
    print("  " + (out or err).replace("\r", "")[:400])

    print("=== 4. openssl 原始请求 /ubmp-gateway/portal/v1/..;/actuator ===")
    cmd = ("printf 'GET /ubmp-gateway/portal/v1/..;/actuator HTTP/1.1\\r\\nHost: %s\\r\\n"
           "Connection: close\\r\\n\\r\\n' | "
           "timeout 10 openssl s_client -quiet -connect 203.0.113.1:443 -servername %s 2>/dev/null | head -3"
           % (R, R))
    out, err = run(cmd, timeout=30)
    print("  " + (out or err).replace("\r", "")[:400])

    print("=== 5. 原始请求 / 与 /index.html (对照组) ===")
    for p in ("/", "/index.html"):
        cmd = ("printf 'GET %s HTTP/1.1\\r\\nHost: %s\\r\\nConnection: close\\r\\n\\r\\n' | "
               "timeout 10 openssl s_client -quiet -connect 203.0.113.1:443 -servername %s 2>/dev/null | head -2"
               % (p, R, R))
        out, err = run(cmd, timeout=30)
        print("  %-14s %s" % (p, (out or err).replace("\r", "")[:120].replace("\n", " | ")))
finally:
    c.close()
print("DONE")
