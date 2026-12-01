"""定位 opengaussmobile 反代返回 400/403 的来源：对比 nginx 代理 与 直连后端。"""
import json
import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(NG["host"], port=int(NG.get("port") or 22), username=NG.get("user"),
          password=NG.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)

CMDS = [
    ("A. 经 nginx 的完整响应头+体(主站)",
     "curl -k -s -D /tmp/h1 --max-time 10 --resolve opengaussmobile.space.com:443:203.0.113.1 "
     "https://opengaussmobile.space.com/ -o /tmp/b1; echo '--- headers ---'; cat /tmp/h1; "
     "echo '--- body(前300) ---'; head -c 300 /tmp/b1"),
    ("B. 直连后端 160.60:443 的响应头+体",
     "curl -k -s -D /tmp/h2 --max-time 10 --resolve opengaussmobile.space.com:443:192.0.2.60 "
     "https://opengaussmobile.space.com/ -o /tmp/b2; echo '--- headers ---'; cat /tmp/h2; "
     "echo '--- body(前300) ---'; head -c 300 /tmp/b2"),
    ("C. nginx access 日志(最近3条该域名)",
     "tail -5 /usr/local/nginx/logs/access.log 2>/dev/null | tail -3; "
     "ls /usr/local/nginx/logs/ | head -10"),
    ("D. nginx error 日志(最近5条)",
     "tail -8 /usr/local/nginx/logs/error.log 2>/dev/null"),
    ("E. 用 http/1.0 与 http/1.1 对比直连后端",
     "echo -n 'http1.0 -> '; curl -k -s -o /dev/null -w '%{http_code}\\n' --http1.0 --max-time 8 "
     "--resolve opengaussmobile.space.com:443:192.0.2.60 https://opengaussmobile.space.com/; "
     "echo -n 'http1.1 -> '; curl -k -s -o /dev/null -w '%{http_code}\\n' --http1.1 --max-time 8 "
     "--resolve opengaussmobile.space.com:443:192.0.2.60 https://opengaussmobile.space.com/"),
    ("F. 直连后端但 Host 改为 IP",
     "echo -n 'Host=192.0.2.60 -> '; curl -k -s -o /dev/null -w '%{http_code}\\n' --max-time 8 "
     "-H 'Host: 192.0.2.60' https://192.0.2.60/; "
     "echo -n 'Host=opengauss.space.com -> '; curl -k -s -o /dev/null -w '%{http_code}\\n' --max-time 8 "
     "-H 'Host: opengauss.space.com' https://192.0.2.60/"),
    ("G. 后端 443 是否 nginx/ingress",
     "echo | timeout 8 openssl s_client -connect 192.0.2.60:443 -servername opengaussmobile.space.com 2>/dev/null "
     "| grep -E '^subject|^issuer|HTTP/' | head -4"),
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
print("DIAG_DONE")
