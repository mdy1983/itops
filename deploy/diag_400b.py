"""取完整访问日志行 + 精确模拟 nginx 反代的请求（HTTP/1.0 + Connection: close）。"""
import json
import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(NG["host"], port=int(NG.get("port") or 22), username=NG.get("user"),
          password=NG.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)

CMDS = [
    ("完整 json_access 行(opengaussmobile)",
     "tail -3000 /usr/local/nginx/logs/json_access.log 2>/dev/null | grep -a 'opengaussmobile' | tail -2"),
    ("错误日志中与 upstream/400 相关",
     "tail -300 /usr/local/nginx/logs/error.log 2>/dev/null | grep -aiE 'opengauss|upstream|400' | tail -8"),
    ("模拟 nginx: HTTP/1.0 + Connection: close + Host + 空Cookie",
     "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --http1.0 -H 'Connection: close' --max-time 8 "
     "-H 'Host: opengaussmobile.space.com' -H 'Cookie: ' -H 'X-Forwarded-Proto: https' "
     "-H 'X-Real-IP: 192.0.2.1' -H 'X-Forwarded-For: 192.0.2.1' https://192.0.2.60/"),
    ("同上但不加 Connection: close",
     "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --http1.0 --max-time 8 "
     "-H 'Host: opengaussmobile.space.com' -H 'Cookie: ' https://192.0.2.60/"),
    ("HTTP/1.0 不带任何自定义头",
     "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --http1.0 --max-time 8 https://192.0.2.60/"),
    ("HTTP/1.1 不带任何自定义头",
     "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --http1.1 --max-time 8 https://192.0.2.60/"),
    ("HTTP/1.0 + Connection: close（不带 Host/自定义头）",
     "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --http1.0 -H 'Connection: close' --max-time 8 "
     "https://192.0.2.60/"),
    ("直接用 openssl 手工发 HTTP/1.0 请求看后端原始响应",
     "printf 'GET / HTTP/1.0\\r\\nHost: opengaussmobile.space.com\\r\\n\\r\\n' | "
     "timeout 8 openssl s_client -quiet -connect 192.0.2.60:443 -servername opengaussmobile.space.com "
     "2>/dev/null | head -12"),
]
try:
    for t, cmd in CMDS:
        print("=== %s ===" % t, flush=True)
        _, o, e = c.exec_command(cmd, timeout=60)
        out = o.read().decode("utf-8", "replace").strip()
        err = e.read().decode("utf-8", "replace").strip()
        print(out[:2200] if out else "(无输出)", flush=True)
        if err:
            print("  [err] " + err[:200], flush=True)
        print(flush=True)
finally:
    c.close()
print("DONE")
