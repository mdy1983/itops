"""163.50 第二轮勘察：证书 / prefix / 站点模板 / 160.60 后端协议 / DNS。"""
import json
import paramiko

ng = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(ng["host"], port=int(ng.get("port") or 22), username=ng.get("user"),
          password=ng.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)

CMDS = [
    ("nginx 运行进程参数(运行时 prefix)",
     "ps -ef | grep '[n]ginx: master' | head -2"),
    ("space.com / 通配符证书",
     "ls /usr/local/nginx/ssl/ | grep -i 'space\\|wildcard\\|2024' | head -20"),
    ("证书清单(全部)",
     "ls /usr/local/nginx/ssl/*.crt 2>/dev/null | xargs -n1 basename | head -40"),
    ("/usr/local/nginx/html 内容",
     "ls -la /usr/local/nginx/html/ 2>/dev/null | head -12"),
    ("一个现有 443 站点模板(取 60 行)",
     "f=$(grep -rl 'listen.*443' /usr/local/nginx/virtual/*.conf 2>/dev/null | head -1); "
     "echo FILE=$f; head -60 $f 2>/dev/null"),
    ("160.60:443 是否 https",
     "curl -k -s -o /dev/null -w 'https443 http=%{http_code} tls=%{time_appconnect} cn=%{ssl_verify_result}\\n' "
     "--max-time 8 https://192.0.2.60/ 2>&1 | head -2"),
    ("160.60:443 证书主题",
     "echo | timeout 8 openssl s_client -connect 192.0.2.60:443 -servername opengaussmobile.space.com 2>/dev/null "
     "| openssl x509 -noout -subject -issuer -dates 2>/dev/null | head -6"),
    ("160.60:80 / 30000 / 9113 探测",
     "for u in http://192.0.2.60/ http://192.0.2.60:30000/ http://192.0.2.60:9113/; do "
     "echo -n \"$u -> \"; curl -s -o /dev/null -w '%{http_code}\\n' --max-time 6 $u 2>&1 | head -1; done"),
    ("160.60:30000 标题",
     "curl -s --max-time 8 http://192.0.2.60:30000/ 2>/dev/null | grep -o '<title>[^<]*</title>' | head -2"),
    ("htpasswd 工具",
     "which htpasswd openssl 2>/dev/null; ls -d /opt/nginx/conf 2>/dev/null"),
    ("现有站点里用到的 server 写法样本",
     "grep -rh 'ssl_certificate\\|include ' /usr/local/nginx/virtual/*.conf 2>/dev/null | sort -u | head -15"),
]
try:
    for title, cmd in CMDS:
        print("=== %s ===" % title, flush=True)
        try:
            _, o, e = c.exec_command(cmd, timeout=45)
            out = o.read().decode("utf-8", "replace").strip()
            err = e.read().decode("utf-8", "replace").strip()
            print(out[:2500] if out else "(无输出)", flush=True)
            if err:
                print("   [err] " + err[:200], flush=True)
        except Exception as ex:
            print("   [EXC] %s: %s" % (type(ex).__name__, str(ex)[:150]), flush=True)
        print(flush=True)
finally:
    c.close()
print("RECON2_DONE")
