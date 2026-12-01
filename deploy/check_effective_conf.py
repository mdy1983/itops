"""确认配置是否生效、请求命中哪个 server、443 监听者是谁。"""
import json
import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(NG["host"], port=int(NG.get("port") or 22), username=NG.get("user"),
          password=NG.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)

CMDS = [
    ("nginx -T 中是否含我的 server 块",
     "/usr/local/nginx/sbin/nginx -T 2>/dev/null | grep -n 'opengaussmobile' | head -8"),
    ("nginx -T 里 virtual include 上下文",
     "/usr/local/nginx/sbin/nginx -T 2>/dev/null | grep -n 'include /usr/local/nginx/virtual' | head -5"),
    ("443 监听者",
     "ss -ltnp 2>/dev/null | grep ':443' | head -4"),
    ("本机 curl 走 203.0.113.1 + Host 头",
     "curl -k -s -D /tmp/hh --max-time 10 -H 'Host: opengaussmobile.space.com' "
     "https://203.0.113.1/ -o /tmp/bb; head -6 /tmp/hh; echo '--- body ---'; head -c 150 /tmp/bb"),
    ("http 块默认 access_log 是哪个",
     "/usr/local/nginx/sbin/nginx -T 2>/dev/null | grep -n 'access_log' | head -8"),
    ("json_access.log 尾部(最近3行)",
     "tail -3 /usr/local/nginx/logs/json_access.log 2>/dev/null | cut -c1-400"),
    ("access.log 尾部(最近3行)",
     "tail -3 /usr/local/nginx/logs/access.log 2>/dev/null | cut -c1-300"),
    ("所有 server_name 含 opengauss 的 server 块",
     "grep -rn 'opengauss' /usr/local/nginx/virtual/ 2>/dev/null | head -10"),
]
try:
    for t, cmd in CMDS:
        print("=== %s ===" % t, flush=True)
        _, o, e = c.exec_command(cmd, timeout=60)
        out = o.read().decode("utf-8", "replace").strip()
        err = e.read().decode("utf-8", "replace").strip()
        print(out[:1800] if out else "(无输出)", flush=True)
        if err:
            print("  [err] " + err[:200], flush=True)
        print(flush=True)
finally:
    c.close()
print("CHK_DONE")
