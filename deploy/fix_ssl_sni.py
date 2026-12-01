"""验证 SNI/Host 不匹配导致后端 400，并部署 proxy_ssl_name 修复。"""
import base64
import json
import time

import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
HOST, PORT = NG["host"], int(NG.get("port") or 22)
SITE = "/usr/local/nginx/virtual/opengaussmobile-space-com.conf"
STAMP = time.strftime("%Y%m%d_%H%M%S")

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, port=PORT, username=NG.get("user"), password=NG.get("password"),
          timeout=20, banner_timeout=30, auth_timeout=30)


def run(cmd, timeout=60):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    return o.read().decode("utf-8", "replace").strip(), e.read().decode("utf-8", "replace").strip()


def put(path, content):
    b64 = base64.b64encode(content.encode("utf-8")).decode()
    return run("printf '%%s' '%s' | base64 -d > %s && chmod 644 %s && wc -c %s"
               % (b64, path, path, path))


try:
    print("=== 1. 验证假设：SNI=k8s_server 但 Host=真实域名 → 后端 400 ===")
    for label, cmd in (
        ("SNI=k8s_server + Host=k8s_server", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 "
         "--resolve k8s_server:443:192.0.2.60 https://k8s_server/"),
        ("SNI=k8s_server + Host=opengaussmobile.space.com", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 "
         "--resolve k8s_server:443:192.0.2.60 -H 'Host: opengaussmobile.space.com' https://k8s_server/"),
        ("SNI=opengaussmobile.space.com + Host=同名", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 "
         "--resolve opengaussmobile.space.com:443:192.0.2.60 https://opengaussmobile.space.com/"),
    ):
        out, err = run(cmd, timeout=30)
        print("   %-46s -> %s" % (label, out or err[:80]))

    print("=== 2. 读回现有配置，确认待改点 ===")
    out, _ = run("grep -n 'proxy_ssl_server_name\\|proxy_pass https\\|proxy_ssl_verify' %s" % SITE)
    print(out)

    print("=== 3. 打补丁：为 https 反代补 proxy_ssl_name $host; ===")
    src = run("cat %s" % SITE)[0]
    old = ("        proxy_ssl_server_name on;\n"
           "        proxy_ssl_verify off;\n"
           "        proxy_ssl_protocols TLSv1.2 TLSv1.3;\n")
    new = ("        proxy_ssl_server_name on;\n"
           "        # 关键：默认 SNI 取 proxy_pass 的主机名(这里是 upstream 组名 k8s_server)，\n"
           "        #       后端 nginx 会用 SNI 选虚拟主机，组名未知 → 与 Host 不匹配 → 返回 400。\n"
           "        #       显式指定 SNI 与真实域名一致。\n"
           "        proxy_ssl_name $host;\n"
           "        proxy_ssl_verify off;\n"
           "        proxy_ssl_protocols TLSv1.2 TLSv1.3;\n")
    cnt = src.count(old)
    print("   待改块数:", cnt)
    if cnt != 2:
        print("   [ABORT] 锚点命中 %d 次（应为 2）" % cnt)
        raise SystemExit(1)
    src = src.replace(old, new)
    run("cp -a %s %s.bak-%s" % (SITE, SITE, STAMP))
    out, err = put(SITE, src)
    print("   写入:", out or err[:120])

    print("=== 4. nginx -t ===")
    out, err = run("/usr/local/nginx/sbin/nginx -t 2>&1")
    if "test is successful" not in (out + err):
        print("   [ABORT] 语法失败，回滚")
        run("cp -a %s.bak-%s %s" % (SITE, STAMP, SITE))
        print(run("/usr/local/nginx/sbin/nginx -t 2>&1")[0][:300])
        raise SystemExit(1)
    print("   语法 OK")

    print("=== 5. reload ===")
    print("   " + run("/usr/local/nginx/sbin/nginx -s reload 2>&1")[0][:200])
    time.sleep(2)

    print("=== 6. 全量验证 ===")
    tests = [
        ("主站 /", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/"),
        ("主站 / (spaceicloud 域名)", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.spaceicloud.com:443:203.0.113.1 https://opengaussmobile.spaceicloud.com/"),
        ("grafana /kube-admin/grafana/", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/kube-admin/grafana/"),
        ("monitoring-nginx-60 (无认证→401)", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/monitoring-nginx-60/"),
        ("monitoring-nginx-60 (带认证→200)", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "-u monitoring:Og7mQp2xK9vL4rTb --resolve opengaussmobile.space.com:443:203.0.113.1 "
         "https://opengaussmobile.space.com/monitoring-nginx-60/"),
        ("druid 拦截→403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/x/druid/login.html"),
        ("actuator 拦截→403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/actuator/env"),
        (".env 拦截→403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/.env"),
        ("swagger 拦截→403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/swagger-ui.html"),
        ("路径穿越拦截→403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 "
         "https://opengaussmobile.space.com/ubmp-gateway/portal/v1/..;/actuator"),
        ("WebSocket 合法Origin→非403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "-H 'Origin: https://opengaussmobile.spaceicloud.com' "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/socket.io/"),
        ("WebSocket 非法Origin→403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "-H 'Origin: https://evil.example.com' "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/socket.io/"),
    ]
    for name, cmd in tests:
        out, err = run(cmd, timeout=40)
        print("   %-34s -> %s" % (name, (out or err).strip()[:60]))
finally:
    c.close()
print("FIX_DONE")
