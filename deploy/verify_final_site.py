"""最终验收：读回配置全文 + 全量功能验证（含 openssl 原始请求）。"""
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


def raw(path):
    cmd = ("printf 'GET %s HTTP/1.1\\r\\nHost: %s\\r\\nConnection: close\\r\\n\\r\\n' | "
           "timeout 10 openssl s_client -quiet -connect 203.0.113.1:443 -servername %s 2>/dev/null | head -1"
           % (path, R, R))
    return run(cmd, timeout=30)[0].strip()


try:
    print("=== 站点配置文件行数 ===")
    print(run("wc -l /usr/local/nginx/virtual/opengaussmobile-space-com.conf")[0])

    print("=== 片段文件(非注释行) ===")
    for f in ("headers.conf", "proxy_headers.conf", "location.conf"):
        print("--- %s ---" % f)
        print(run("grep -v '^#' /usr/local/nginx/conf/parts/%s | grep -v '^$'" % f)[0][:400])

    print("=== 功能验收（curl）===")
    cases = [
        ("主站 /", "https://" + R + "/", ""),
        ("主站 /index.html", "https://" + R + "/index.html", ""),
        ("grafana /kube-admin/grafana/", "https://" + R + "/kube-admin/grafana/", ""),
        ("monitoring 无认证→401", "https://" + R + "/monitoring-nginx-60/", ""),
        ("monitoring 带认证→200", "https://" + R + "/monitoring-nginx-60/", "-u monitoring:Og7mQp2xK9vL4rTb"),
        ("druid→403", "https://" + R + "/x/druid/login.html", ""),
        ("actuator→403", "https://" + R + "/actuator/env", ""),
        (".env→403", "https://" + R + "/.env", ""),
        ("swagger→403", "https://" + R + "/swagger-ui.html", ""),
    ]
    for name, url, extra in cases:
        cmd = ("curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 " + extra +
               "--resolve " + R + ":443:203.0.113.1 " + url)
        out, err = run(cmd, timeout=40)
        print("   %-28s -> %s" % (name, (out or err).strip()[:30]))

    print("=== 路径穿越拦截（openssl 原始请求，绕过 curl 规范化）===")
    for p in ("/a/..;/b", "/ubmp-gateway/portal/v1/..;/actuator"):
        print("   %-40s -> %s" % (p, raw(p)))

    print("=== 服务状态与既有站点抽查 ===")
    print("   nginx master:", run("ps -ef | grep '[n]ginx: master' | wc -l")[0])
    for dom in ("dev.example.com", "codeless.spaceicloud.com", "itops.example.com"):
        cmd = ("curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 --resolve " + dom +
               ":443:203.0.113.1 https://" + dom + "/")
        out, _ = run(cmd, timeout=30)
        print("   %-30s -> %s" % (dom, out.strip()[:20]))
    print("   配置文件备份:", run("ls -1 /usr/local/nginx/virtual/opengaussmobile-space-com.conf.bak-* 2>/dev/null")[0][:300])
finally:
    c.close()
print("VERIFY_DONE")
