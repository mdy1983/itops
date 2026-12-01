"""逐项隔离：到底是哪个请求头让后端 nginx 返回 400。"""
import json
import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(NG["host"], port=int(NG.get("port") or 22), username=NG.get("user"),
          password=NG.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)

B = "https://192.0.2.60/"
H = "-H 'Host: opengaussmobile.space.com'"
FULL = ("-H 'Host: opengaussmobile.space.com' -H 'Cookie: ' -H 'X-Forwarded-Proto: https' "
        "-H 'X-Real-IP: 192.0.2.1' -H 'X-Forwarded-For: 192.0.2.1'")
CASES = [
    ("0 基线 默认Host(192.0.2.60)", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 {B}"),
    ("1 Host=域名", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 {H} {B}"),
    ("2 Host=域名+空Cookie", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 {H} -H 'Cookie: ' {B}"),
    ("3 Host=域名+XFP", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 {H} -H 'X-Forwarded-Proto: https' {B}"),
    ("4 Host=域名+XRealIP+XFF", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 {H} -H 'X-Real-IP: 192.0.2.1' -H 'X-Forwarded-For: 192.0.2.1' {B}"),
    ("5 全套nginx头(含空Cookie)", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 {FULL} {B}"),
    ("6 全套+HTTP1.0", "curl -k -s -o /dev/null -w '%{http_code}' --http1.0 --max-time 8 {FULL} {B}"),
    ("7 全套+HTTP1.1+Conn close", "curl -k -s -o /dev/null -w '%{http_code}' --http1.1 -H 'Connection: close' --max-time 8 {FULL} {B}"),
    ("8 Host=opengauss.space.com", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 -H 'Host: opengauss.space.com' {B}"),
    ("9 域名+空Cookie+index.html", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 {H} -H 'Cookie: ' {B}index.html"),
    ("10 不带Host(用IP)+空Cookie", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 -H 'Cookie: ' {B}"),
]
try:
    for name, cmd in CASES:
        _, o, e = c.exec_command(cmd.replace("{B}", B).replace("{H}", H).replace("{FULL}", FULL),
                                 timeout=30)
        out = o.read().decode("utf-8", "replace").strip()
        print("  %-34s -> %s" % (name, out or "(空)"), flush=True)
    print(flush=True)
    print("=== nginx access 日志中该域名的请求 ===", flush=True)
    _, o, e = c.exec_command("grep -a 'opengaussmobile' /usr/local/nginx/logs/access.log 2>/dev/null | tail -6",
                             timeout=40)
    print(o.read().decode("utf-8", "replace")[:1500], flush=True)
finally:
    c.close()
print("ISO_DONE")
