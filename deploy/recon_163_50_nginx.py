"""163.50 nginx 勘察：片段文件 / upstream / 160.60 相关配置 / 证书 / 站点模板。"""
import json
import paramiko

ng = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(ng["host"], port=int(ng.get("port") or 22), username=ng.get("user"),
          password=ng.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)

SCOPE = "/usr/local/nginx /opt/nginx /usr/sbin/shtp /etc/nginx"
CMDS = [
    ("nginx 编译 prefix",
     "/usr/local/nginx/sbin/nginx -V 2>&1 | grep -o -- '--prefix=[^ ]*' | head -1"),
    ("片段文件 headers/proxy_headers/location",
     "timeout 25 find %s -maxdepth 5 \\( -name 'headers.conf' -o -name 'proxy_headers.conf' "
     "-o -name 'location.conf' \\) 2>/dev/null | head -20" % SCOPE),
    ("upstream k8s_server/grafana_server",
     "timeout 25 grep -rl 'upstream k8s_server\\|upstream grafana_server' %s 2>/dev/null | head -10" % SCOPE),
    ("所有 upstream 定义所在文件",
     "timeout 25 grep -rln '^ *upstream ' %s 2>/dev/null | head -10" % SCOPE),
    ("192.0.2.60 相关配置",
     "timeout 25 grep -rn '172\\.16\\.160\\.60' /usr/local/nginx/virtual /usr/local/nginx/conf 2>/dev/null | head -15"),
    ("opengauss 相关既有配置",
     "timeout 25 grep -rln 'opengauss' /usr/local/nginx/virtual /usr/local/nginx/conf 2>/dev/null | head -10"),
    ("space 域名的 server_name",
     "timeout 25 grep -rh 'server_name' /usr/local/nginx/virtual/*.conf 2>/dev/null | grep -i 'space\\|opengauss' | head -20"),
    ("ssl 证书目录",
     "ls -la /usr/local/nginx/ssl/ 2>/dev/null | head -20"),
    ("/opt/nginx/conf/conf.d",
     "ls -la /opt/nginx/conf/conf.d/ 2>/dev/null | head -15"),
    ("htpasswd / html 目录",
     "ls -la /opt/nginx/conf/.monitoring_htpasswd 2>&1 | head -3; "
     "ls -d /opt/nginx/html 2>&1 | head -3; ls -d /usr/local/nginx/html 2>&1 | head -3"),
    ("virtual/sit 目录示例",
     "ls /usr/local/nginx/virtual/sit/ 2>/dev/null | head -8"),
    ("160.60 端口连通性(从163.50)",
     "for p in 80 443 9113 30000; do (timeout 3 bash -c \"echo > /dev/tcp/192.0.2.60/$p\" "
     "2>/dev/null && echo \"$p OPEN\" || echo \"$p closed\"); done"),
]
try:
    for title, cmd in CMDS:
        print("=== %s ===" % title, flush=True)
        try:
            _, o, e = c.exec_command(cmd, timeout=40)
            out = o.read().decode("utf-8", "replace").strip()
            err = e.read().decode("utf-8", "replace").strip()
            print(out[:2000] if out else "(无输出)", flush=True)
            if err:
                print("   [err] " + err[:200], flush=True)
        except Exception as ex:
            print("   [EXC] %s: %s" % (type(ex).__name__, str(ex)[:150]), flush=True)
        print(flush=True)
finally:
    c.close()
print("RECON_DONE")
