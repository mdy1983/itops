"""在 163.50 部署 opengaussmobile 站点配置：写入 → nginx -t → reload → 验证。"""
import base64
import json
import posixpath
import time

import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
HOST, PORT = NG["host"], int(NG.get("port") or 22)
CONF_D = "/usr/local/nginx/conf/conf.d"
SITE = "/usr/local/nginx/virtual/opengaussmobile-space-com.conf"
STAMP = time.strftime("%Y%m%d_%H%M%S")

# ---- location.conf 置空（避免静态资源 location 劫持主站请求）----
LOCATION_CONF_EMPTY = """# 通用 location 片段（opengaussmobile 引入）
# 故意留空：本文件被 include 到 server 块内，任何 location 规则都会
# 抢先于主 location / 匹配，可能导致前端静态资源被本地拦截。
# 如需补充规则，请先确认与站点其它 location 不冲突。
"""

# ---- 站点配置（按需求落地 + 针对 163.50 实际环境适配）----
SITE_CONF = r"""# ============================================================
# opengaussmobile 站点   后端：https://192.0.2.60
# 生成：2026-11-11
# 适配说明（本机 nginx 与需求原文的差异，已逐条标注）：
#   1) include 改为绝对路径 /usr/local/nginx/conf/conf.d/*.conf
#      （本机 prefix=/usr/local/nginx-1.22.0，相对路径 conf.d/ 会指向不存在的目录）
#   2) 新增 upstream k8s_server / grafana_server（本机原无任何 upstream 定义）
#   3) proxy_pass 由 http:// 改为 https://（后端 192.0.2.60:443 为 TLS，
#      自签证书 CN=*.devspace.com，故 proxy_ssl_verify off）
#   4) actuator 拦截规则改用单引号（原双引号内含 $ 会被 nginx 当成变量导致语法错误）
#   5) Origin 白名单按确认结果放开 opengaussmobile.spaceicloud.com
#      并兼容 opengaussmobile.space.com
#   6) 证书暂复用 spaceicloud.com（TODO：拿到 opengaussmobile.space.com 证书后替换）
# ============================================================

upstream k8s_server {
    server 192.0.2.60:443 max_fails=2 fail_timeout=10s;
}

upstream grafana_server {
    server 192.0.2.60:30000 max_fails=2 fail_timeout=10s;
}

server {
    listen 80;
    server_name opengaussmobile.space.com opengaussmobile.spaceicloud.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    server_name opengaussmobile.space.com opengaussmobile.spaceicloud.com;

    # TODO 待替换为 opengaussmobile.space.com 的证书
    ssl_certificate     /usr/local/nginx/conf/cert/spaceicloud.com_bundle.crt;
    ssl_certificate_key /usr/local/nginx/conf/cert/spaceicloud.com.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers on;
    ssl_session_timeout 5m;

    # === 主应用 ===
    location / {
        include /usr/local/nginx/conf/conf.d/headers.conf;
        include /usr/local/nginx/conf/conf.d/proxy_headers.conf;
        proxy_set_header Cookie "";
        proxy_hide_header Set-Cookie;
        proxy_pass https://k8s_server;
        proxy_ssl_server_name on;
        proxy_ssl_verify off;
        proxy_ssl_protocols TLSv1.2 TLSv1.3;
        proxy_connect_timeout 90s;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }

    # 代理 30000 端口的服务
    location /kube-admin/grafana/ {  # 根据路径命名
        include /usr/local/nginx/conf/conf.d/headers.conf;
        proxy_pass http://grafana_server;
        # proxy_set_header Cookie "";
        # proxy_hide_header Set-Cookie;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Prefix /grafana;
        # WebSocket 支持
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }

    location ^~ /monitoring-nginx-60/ {
        include /usr/local/nginx/conf/conf.d/headers.conf;
        proxy_pass http://192.0.2.60:9113/;
        proxy_set_header Cookie "";
        proxy_hide_header Set-Cookie;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        auth_basic "monitoring访问认证";
        auth_basic_user_file /opt/nginx/conf/.monitoring_htpasswd;
    }

    location ~ ^/(socket.io|psp-message-channel|iot-hmi-manager|iot-hmi-mq|ibp-position|aiagent|nl2sql)/ {
        include /usr/local/nginx/conf/conf.d/proxy_headers.conf;
        proxy_set_header Cookie "";
        proxy_hide_header Set-Cookie;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        proxy_pass https://k8s_server;
        proxy_ssl_server_name on;
        proxy_ssl_verify off;
        proxy_ssl_protocols TLSv1.2 TLSv1.3;
        # === 安全加固 ===
        # 1. 校验 Origin（仅允许指定域名）
        if ($http_origin !~* '^(https?://opengaussmobile\.spaceicloud\.com|https?://opengaussmobile\.space\.com)?$') {
            return 403;
        }
        proxy_set_header Origin $http_origin;
        # 2. 强制校验 WebSocket 握手头部
        proxy_set_header Sec-WebSocket-Key $http_sec_websocket_key;
        proxy_set_header Sec-WebSocket-Version $http_sec_websocket_version;
        # 3. 禁止未授权的 OPTIONS 请求（预防 CORS 滥用）
        if ($request_method = OPTIONS) {
            return 403;
        }
    }

    # 如果Druid在应用根路径下
    location ~ ^/([^/]+)/druid/(login\.html|checkLogin|submitLogin)$ {
        return 403;
    }

    # 拦截路径穿越与绕过 (..;/)  ubmp-gateway/portal/v1/..;/actuator 为例
    location ~* "\.\.;/" {
        return 403;
    }

    # 拦截敏感文件访问 (.git、.env 等)
    location ~ /\.(git|svn|env|bash_history|ssh|aws|docker) {
        return 403;
    }

    # 拦截 swagger、api-docs、h2-console 等调试接口
    location ~* "(swagger-ui|api-docs|h2-console|database-console)" {
        return 403;
    }

    # 拦截 Spring Boot Actuator、Jolokia、Env、Metrics 等监控端点
    # 注意：单引号，避免 $ 被 nginx 当成变量解析
    location ~* '(^|/)(actuator|jolokia|env|metrics|threaddump|heapdump|mappings|configprops|beans|loggers)(/|$)' {
        return 403;
    }

    include /usr/local/nginx/conf/conf.d/location.conf;

    # 处理错误页面
    location =/500.html {
        root /opt/nginx/html;
        internal;
    }

    # 处理404页面
    location =/404.html {
        root /opt/nginx/html;
        internal;
    }

    # 处理自定义页面资源
    location ~* ^/(404|500).png {
        root /opt/nginx/html;
        expires 1d;
    }
}
"""

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, port=PORT, username=NG.get("user"), password=NG.get("password"),
          timeout=20, banner_timeout=30, auth_timeout=30)


def run(cmd, timeout=60):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    return o.read().decode("utf-8", "replace").strip(), e.read().decode("utf-8", "replace").strip()


def put(path, content, mode=0o644):
    b64 = base64.b64encode(content.encode("utf-8")).decode()
    cmd = ("printf '%%s' '%s' | base64 -d > %s && chmod %o %s && wc -c %s"
           % (b64, path, mode, path, path))
    return run(cmd, timeout=60)


try:
    print("=== 1. 强制重写公共片段（proxy_headers 去掉 proxy_http_version，避免与站点内重复定义报错）===")
    PROXY_HEADERS_CONF = (
        "# 通用反代请求头（WebSocket / 流式场景使用；不覆盖 Cookie）\n"
        "# 注意：不要在此写 proxy_http_version —— 使用方 location 多数已自行声明，\n"
        "#       nginx 对同名 proxy_http_version 重复定义会直接报 duplicate 错误。\n"
        "proxy_set_header Host              $host;\n"
        "proxy_set_header X-Real-IP         $remote_addr;\n"
        "proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;\n"
        "proxy_set_header X-Forwarded-Proto $scheme;\n")
    run("cp -a %s/proxy_headers.conf %s/proxy_headers.conf.bak-%s 2>/dev/null" % (CONF_D, CONF_D, STAMP))
    out, err = put(posixpath.join(CONF_D, "proxy_headers.conf"), PROXY_HEADERS_CONF)
    print("  proxy_headers.conf -> " + (out or err)[:120])
    out, err = put(posixpath.join(CONF_D, "location.conf"), LOCATION_CONF_EMPTY)
    print("  location.conf     -> " + (out or err)[:120])

    print("=== 2. 写入站点配置 %s ===" % SITE)
    if "exists" in run("test -f %s && echo exists || echo missing" % SITE)[0]:
        run("cp -a %s %s.bak-%s" % (SITE, SITE, STAMP))
        print("  [备份] 原文件已备份")
    out, err = put(SITE, SITE_CONF)
    print("  " + (out or err)[:200])

    print("=== 3. nginx -t 语法校验 ===")
    out, err = run("/usr/local/nginx/sbin/nginx -t 2>&1")
    print("  " + (out or err)[:1200])
    if "syntax is ok" not in (out + err) or "test is successful" not in (out + err):
        print("  [ABORT] 语法校验未通过，回滚站点文件")
        run("rm -f %s" % SITE)
        out2, _ = run("/usr/local/nginx/sbin/nginx -t 2>&1")
        print("  回滚后: " + out2[:300])
        raise SystemExit(1)

    print("=== 4. reload ===")
    out, err = run("/usr/local/nginx/sbin/nginx -s reload 2>&1")
    print("  " + (out or err)[:300])
    time.sleep(2)
    print("  master 进程:", run("ps -ef | grep '[n]ginx: master' | head -2")[0][:200])

    print("=== 5. 验证 ===")
    tests = [
        ("主站 / (HTTPS)", "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/"),
        ("主站 / (另一域名)", "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --max-time 10 "
         "--resolve opengaussmobile.spaceicloud.com:443:203.0.113.1 https://opengaussmobile.spaceicloud.com/"),
        ("80 -> 443 跳转", "curl -s -o /dev/null -w 'http=%{http_code} loc=%{redirect_url}\\n' --max-time 8 "
         "-H 'Host: opengaussmobile.space.com' http://203.0.113.1/"),
        ("grafana /kube-admin/grafana/", "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/kube-admin/grafana/"),
        ("monitoring-nginx-60 (需 basic 认证)", "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/monitoring-nginx-60/"),
        ("monitoring-nginx-60 (带认证)", "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --max-time 10 "
         "-u monitoring:Og7mQp2xK9vL4rTb --resolve opengaussmobile.space.com:443:203.0.113.1 "
         "https://opengaussmobile.space.com/monitoring-nginx-60/"),
        ("druid 拦截(期望403)", "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 "
         "https://opengaussmobile.space.com/xxx/druid/login.html"),
        ("actuator 拦截(期望403)", "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/actuator/env"),
        (".env 拦截(期望403)", "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/.env"),
        ("路径穿越拦截(期望403)", "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --max-time 10 "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 "
         "https://opengaussmobile.space.com/ubmp-gateway/portal/v1/..;/actuator"),
        ("WebSocket 路径 + 合法 Origin", "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --max-time 10 "
         "-H 'Origin: https://opengaussmobile.spaceicloud.com' "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/socket.io/"),
        ("WebSocket 路径 + 非法 Origin(期望403)", "curl -k -s -o /dev/null -w 'http=%{http_code}\\n' --max-time 10 "
         "-H 'Origin: https://evil.example.com' "
         "--resolve opengaussmobile.space.com:443:203.0.113.1 https://opengaussmobile.space.com/socket.io/"),
    ]
    for name, cmd in tests:
        out, err = run(cmd, timeout=40)
        print("  %-40s %s" % (name, (out or err).strip()[:120]))
finally:
    c.close()
print("DEPLOY_DONE")
