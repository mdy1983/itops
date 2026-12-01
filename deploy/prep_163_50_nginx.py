"""在 192.0.2.50 上准备 opengaussmobile 站点所需的缺失依赖（片段文件 / htpasswd / 错误页）。"""
import json
import os
import posixpath
import stat

import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
HOST, PORT = NG["host"], int(NG.get("port") or 22)
USER, PWD = NG.get("user"), NG.get("password")

CONF_D = "/usr/local/nginx/conf/conf.d"
HTPASSWD = "/opt/nginx/conf/.monitoring_htpasswd"
HTMLDIR = "/opt/nginx/html"
BASIC_AUTH_USER = "monitoring"
BASIC_AUTH_PASS = os.environ.get("OA_HTPASS", "Og7mQp2xK9vL4rTb")

HEADERS_CONF = """# 通用反代请求头（opengaussmobile 站点引入）
proxy_set_header Host              $host;
proxy_set_header X-Real-IP         $remote_addr;
proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
"""

PROXY_HEADERS_CONF = """# 通用反代请求头（WebSocket / 流式场景使用；不覆盖 Cookie）
# 注意：不要在此写 proxy_http_version —— 使用方 location 多数已自行声明，
#       nginx 对同名 proxy_http_version 重复定义会直接报 duplicate 错误。
proxy_set_header Host              $host;
proxy_set_header X-Real-IP         $remote_addr;
proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
"""

LOCATION_CONF = """# 通用 location（静态资源缓存策略）
location ~* \\.(js|css|png|jpg|jpeg|gif|ico|svg|woff2?|ttf|eot)$ {
    expires 7d;
    add_header Cache-Control "public, max-age=604800";
}
"""

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, port=PORT, username=USER, password=PWD,
          timeout=20, banner_timeout=30, auth_timeout=30)


def run(cmd, timeout=45):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    out = o.read().decode("utf-8", "replace").strip()
    err = e.read().decode("utf-8", "replace").strip()
    return out, err


def write_file(path, content, mode=0o644):
    """用 base64 传输写文件（避免引号/编码问题）。"""
    import base64
    b64 = base64.b64encode(content.encode("utf-8")).decode()
    cmd = ("mkdir -p %s && printf '%%s' '%s' | base64 -d > %s && chmod %o %s && "
           "wc -c %s" % (posixpath.dirname(path), b64, path, mode, path, path))
    out, err = run(cmd, timeout=60)
    return out, err


try:
    print("=== 1. 创建公共片段文件 (%s) ===" % CONF_D)
    for name, content in (("headers.conf", HEADERS_CONF),
                          ("proxy_headers.conf", PROXY_HEADERS_CONF),
                          ("location.conf", LOCATION_CONF)):
        p = posixpath.join(CONF_D, name)
        if "exists" in run("test -f %s && echo exists || echo missing" % p)[0]:
            print("  [SKIP] %s 已存在" % p)
            continue
        out, err = write_file(p, content)
        print("  [OK] %s -> %s %s" % (name, out.strip(), err[:80]))

    print("=== 2. 创建 basic 认证口令文件 ===")
    out, err = run("mkdir -p /opt/nginx/conf && "
                   "htpasswd -B -c %s %s '%s' >/dev/null 2>&1 && "
                   "chmod 600 %s && ls -l %s"
                   % (HTPASSWD, BASIC_AUTH_USER, BASIC_AUTH_PASS, HTPASSWD, HTPASSWD))
    print("  " + (out or err)[:300])

    print("=== 3. 创建错误页目录 /opt/nginx/html ===")
    out, err = run("mkdir -p %s && ls -d %s" % (HTMLDIR, HTMLDIR))
    print("  " + (out or err)[:200])
    for name, title in (("404.html", "404 Not Found"), ("500.html", "500 Internal Server Error")):
        p = posixpath.join(HTMLDIR, name)
        if "exists" in run("test -f %s && echo exists || echo missing" % p)[0]:
            print("  [SKIP] %s 已存在" % p)
            continue
        html = ("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                "<title>%s</title><style>body{font-family:system-ui,Arial,sans-serif;"
                "background:#0f172a;color:#e2e8f0;display:flex;align-items:center;"
                "justify-content:center;height:100vh;margin:0}div{text-align:center}"
                "h1{font-size:64px;margin:0 0 8px}p{color:#94a3b8;margin:0}</style></head>"
                "<body><div><h1>%s</h1><p>IT 统一运维平台 · 站点反代</p></div></body></html>"
                % (title, title.split()[0]))
        out, err = write_file(p, html)
        print("  [OK] %s -> %s" % (name, out.strip()))
    # 404/500 png（占位小图，1x1 透明 PNG）
    png_b64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
               "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
    for name in ("404.png", "500.png"):
        p = posixpath.join(HTMLDIR, name)
        if "exists" in run("test -f %s && echo exists || echo missing" % p)[0]:
            continue
        cmd = "printf '%s' | base64 -d > %s" % (png_b64, p)
        out, err = run(cmd)
        print("  [OK] %s" % name)

    print("=== 4. 校验 ===")
    out, _ = run("ls -l %s/headers.conf %s/proxy_headers.conf %s/location.conf %s "
                 "2>&1; echo ---; head -3 %s/headers.conf"
                 % (CONF_D, CONF_D, CONF_D, HTPASSWD, CONF_D))
    print(out[:900])
finally:
    c.close()
print("PREP_DONE")
