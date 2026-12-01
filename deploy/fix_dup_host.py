"""修复重复 Host 头：片段拆分为互补 + 移出全局 include 目录 + 全量验证。"""
import base64
import json
import time

import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
HOST, PORT = NG["host"], int(NG.get("port") or 22)
SITE = "/usr/local/nginx/virtual/opengaussmobile-space-com.conf"
PARTS = "/usr/local/nginx/conf/parts"
CONF_D = "/usr/local/nginx/conf/conf.d"
STAMP = time.strftime("%Y%m%d_%H%M%S")

HEADERS_EMPTY = """# 通用反代请求头（opengaussmobile 站点引入）
# 故意留空：本片段与 proxy_headers.conf 内容互补，避免同一 location 重复
#       include 时把同一个 proxy_set_header（如 Host）发两次 —— nginx 的
#       proxy_set_header 是累加语义，重复 Host 会被后端 nginx 判为非法请求并返回 400。
# 如需新增头，请先确认其它 location 不会重复声明同名头。
"""

PROXY_HEADERS = """# 通用反代请求头（WebSocket / 流式场景使用；不覆盖 Cookie）
# 注意：不要在此写 proxy_http_version —— 使用方 location 多数已自行声明，
#       nginx 对同名 proxy_http_version 重复定义会直接报 duplicate 错误。
proxy_set_header Host              $host;
proxy_set_header X-Real-IP         $remote_addr;
proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
"""

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, port=PORT, username=NG.get("user"), password=NG.get("password"),
          timeout=20, banner_timeout=30, auth_timeout=30)


def run(cmd, timeout=60):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    return o.read().decode("utf-8", "replace").strip(), e.read().decode("utf-8", "replace").strip()


def put(path, content):
    b64 = base64.b64encode(content.encode("utf-8")).decode()
    cmd = "mkdir -p " + posixpath_dir(path) + " && printf '%s' '" + b64 + "' | base64 -d > " + path + " && wc -c " + path
    return run(cmd, timeout=60)


def posixpath_dir(p):
    return p.rsplit("/", 1)[0]


try:
    print("=== 1. 建立专用片段目录 %s ===" % PARTS)
    run("mkdir -p %s" % PARTS)
    print("  headers.conf(空):", put(PARTS + "/headers.conf", HEADERS_EMPTY)[0])
    print("  proxy_headers.conf(四件套):", put(PARTS + "/proxy_headers.conf", PROXY_HEADERS)[0])

    print("=== 2. 从全局 include 目录移除旧片段（避免影响其它站点/全局上下文）===")
    for f in ("headers.conf", "proxy_headers.conf"):
        p = CONF_D + "/" + f
        run("cp -a %s %s.bak-%s 2>/dev/null; rm -f %s" % (p, p, STAMP, p))
        print("  移除 %s -> %s" % (p, run("test -f %s && echo 仍存在 || echo 已移除" % p)[0]))
    print("  conf.d 现有内容:", run("ls %s" % CONF_D)[0][:300])

    print("=== 3. 更新站点配置中的 include 路径 ===")
    src = run("cat %s" % SITE)[0]
    old_h = "include /usr/local/nginx/conf/conf.d/headers.conf;"
    old_p = "include /usr/local/nginx/conf/conf.d/proxy_headers.conf;"
    print("  锚点 headers=%d proxy_headers=%d" % (src.count(old_h), src.count(old_p)))
    src = src.replace(old_h, "include %s/headers.conf;" % PARTS)
    src = src.replace(old_p, "include %s/proxy_headers.conf;" % PARTS)
    run("cp -a %s %s.bak-%s" % (SITE, SITE, STAMP))
    b64 = base64.b64encode(src.encode("utf-8")).decode()
    print("  写入:", run("printf '%s' '" + b64 + "' | base64 -d > " + SITE + " && wc -c " + SITE)[0])

    print("=== 4. nginx -t ===")
    out, err = run("/usr/local/nginx/sbin/nginx -t 2>&1")
    if "test is successful" not in (out + err):
        print("  [ABORT] 语法失败，回滚")
        run("cp -a %s.bak-%s %s" % (SITE, STAMP, SITE))
        print(run("/usr/local/nginx/sbin/nginx -t 2>&1")[0][:400])
        raise SystemExit(1)
    print("  语法 OK")

    print("=== 5. reload ===")
    print("  " + run("/usr/local/nginx/sbin/nginx -s reload 2>&1")[0][:150])
    time.sleep(2)

    print("=== 6. 全量验证 ===")
    tests = [
        ("主站 /", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/"),
        ("主站 / (spaceicloud 域名)", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.spaceicloud.com:443:203.0.113.1 https://opengaussmobile.spaceicloud.com/"),
        ("grafana /kube-admin/grafana/", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/kube-admin/grafana/"),
        ("monitoring-nginx-60 无认证→401", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/monitoring-nginx-60/"),
        ("monitoring-nginx-60 带认证→200", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "-u monitoring:Og7mQp2xK9vL4rTb --resolve opengaussmobile.space.com:443:203.0.113.1 "
         "https://opengaussmobile.space.com/monitoring-nginx-60/"),
        ("druid 拦截→403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/x/druid/login.html"),
        ("actuator 拦截→403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/actuator/env"),
        (".env 拦截→403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/.env"),
        ("swagger 拦截→403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:127:203.0.113.1 https://opengaussmobile.space.com/swagger-ui.html".replace("127:127", "127")),
        ("路径穿越拦截→403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 "
         "https://opengaussmobile.space.com/ubmp-gateway/portal/v1/..;/actuator"),
        ("WebSocket 合法Origin→非403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "-H 'Origin: https://opengaussmobile.spaceicloud.com' "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/socket.io/"),
        ("WebSocket 非法Origin→403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "-H 'Origin: https://evil.example.com' "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/socket.io/"),
        ("80 端口 301", "curl -s -o /dev/null -w '%{http_code}' --max-time 8 "
         "-H 'Host: opengaussmobile.space.com' http://203.0.113.1/"),
    ]
    for name, cmd in tests:
        out, err = run(cmd, timeout=40)
        print("   %-32s -> %s" % (name, (out or err).strip()[:50]))
finally:
    c.close()
print("FIX2_DONE")
