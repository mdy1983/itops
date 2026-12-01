"""在 163.50 临时建一组多端口探针 server，一次 reload 对比 6 种反代参数组合。"""
import base64
import json
import time

import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
HOST, PORT = NG["host"], int(NG.get("port") or 22)
PROBE = "/usr/local/nginx/virtual/_tmp-probe-opengauss.conf"

PROBE_CONF = """# ===== 临时探针（诊断用，验证后删除）=====
server {
    listen 8443; server_name _;
    location / {   # A: 直连 IP，无 upstream
        proxy_set_header Host $host;
        proxy_pass https://192.0.2.60;
        proxy_ssl_verify off;
    }
}
server {
    listen 8444; server_name _;
    location / {   # B: upstream + ssl_verify off（现状）
        proxy_set_header Host $host;
        proxy_pass https://k8s_server;
        proxy_ssl_verify off;
    }
}
server {
    listen 8445; server_name _;
    location / {   # C: upstream + ssl_verify off + 不清空 Cookie
        proxy_set_header Host $host;
        proxy_pass https://k8s_server;
        proxy_ssl_verify off;
    }
}
server {
    listen 8446; server_name _;
    location / {   # D: upstream + 只带 Host
        proxy_set_header Host $host;
        proxy_pass https://k8s_server;
        proxy_ssl_verify off;
        proxy_set_header Cookie "";
        proxy_set_header X-Real-IP "";
        proxy_set_header X-Forwarded-For "";
        proxy_set_header X-Forwarded-Proto "";
    }
}
server {
    listen 8447; server_name _;
    location / {   # E: upstream + 清空 Accept-Encoding
        proxy_set_header Host $host;
        proxy_set_header Accept-Encoding "";
        proxy_pass https://k8s_server;
        proxy_ssl_verify off;
    }
}
server {
    listen 8448; server_name _;
    location / {   # F: 走 http(80)
        proxy_set_header Host $host;
        proxy_pass http://192.0.2.60:80;
    }
}
server {
    listen 8449; server_name _;
    location / {   # G: upstream + 默认 ssl_verify(会失败) + 显式 name
        proxy_set_header Host $host;
        proxy_pass https://k8s_server;
        proxy_ssl_server_name on;
        proxy_ssl_name opengaussmobile.space.com;
        proxy_ssl_verify off;
        proxy_http_version 1.1;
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


def put(path, content):
    b64 = base64.b64encode(content.encode("utf-8")).decode()
    return run("printf '%%s' '%s' | base64 -d > %s && wc -c %s" % (b64, path, path))


try:
    print("=== 写入探针配置 ===")
    out, err = put(PROBE, PROBE_CONF)
    print("  " + (out or err)[:150])
    out, err = run("/usr/local/nginx/sbin/nginx -t 2>&1")
    if "test is successful" not in (out + err):
        print("  [ABORT] 语法失败")
        print(out[:600])
        raise SystemExit(1)
    print("  语法 OK")
    run("/usr/local/nginx/sbin/nginx -s reload 2>&1")
    time.sleep(2)

    print("=== 探针结果 ===")
    for port, desc in ((8443, "A 直连IP+无upstream"), (8444, "B upstream现状"),
                       (8445, "C upstream+不清Cookie"), (8446, "D upstream+只留Host"),
                       (8447, "E upstream+清Accept-Encoding"),
                       (8448, "F 走http:80"), (8449, "G upstream+ssl_name+http1.1")):
        cmd = ("curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
               "-H 'Host: opengaussmobile.space.com' https://203.0.113.1:%d/" % port)
        out, err = run(cmd, timeout=30)
        print("   %-4d %-28s -> %s" % (port, desc, (out or err).strip()[:40]))

    print("=== 补充：单独测空Cookie头到后端 ===")
    for label, extra in (("带空Cookie", "-H 'Cookie: '"),
                         ("不带Cookie", ""),
                         ("带Accept-Encoding: gzip", "-H 'Accept-Encoding: gzip'"),
                         ("带UA+Accept", "-H 'User-Agent: curl/7.29.0' -H 'Accept: */*'")):
        cmd = ("curl -k -s -o /dev/null -w '%%{http_code}' --max-time 8 %s "
               "-H 'Host: opengaussmobile.space.com' https://192.0.2.60/" % extra)
        out, err = run(cmd, timeout=30)
        print("   %-26s -> %s" % (label, (out or err).strip()[:40]))

    print("=== 清理探针 ===")
    run("rm -f %s" % PROBE)
    run("/usr/local/nginx/sbin/nginx -t 2>&1 >/dev/null && /usr/local/nginx/sbin/nginx -s reload 2>&1")
    print("   已删除并 reload")
    out, _ = run("ss -ltn 2>/dev/null | grep -c ':844'")
    print("   残留 844x 监听数:", out)
finally:
    c.close()
print("PROBE_DONE")
