"""定位到底是哪个 include / 哪个请求头导致后端 400：复刻主 location 的 include 组合。"""
import base64
import json
import time

import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
HOST, PORT = NG["host"], int(NG.get("port") or 22)
PROBE = "/usr/local/nginx/virtual/_tmp-probe2-opengauss.conf"
D = "/usr/local/nginx/conf/conf.d"

PROBE_CONF = """# ===== 临时探针2 =====
server {
    listen 8460; server_name _;
    location / {
        include {D}/headers.conf;
        include {D}/proxy_headers.conf;
        proxy_set_header Cookie "";
        proxy_hide_header Set-Cookie;
        proxy_pass https://k8s_server;
        proxy_ssl_server_name on; proxy_ssl_name $host; proxy_ssl_verify off;
    }
}
server {
    listen 8461; server_name _;
    location / {
        include {D}/headers.conf;
        proxy_set_header Cookie "";
        proxy_pass https://k8s_server;
        proxy_ssl_server_name on; proxy_ssl_name $host; proxy_ssl_verify off;
    }
}
server {
    listen 8462; server_name _;
    location / {
        include {D}/proxy_headers.conf;
        proxy_set_header Cookie "";
        proxy_pass https://k8s_server;
        proxy_ssl_server_name on; proxy_ssl_name $host; proxy_ssl_verify off;
    }
}
server {
    listen 8463; server_name _;
    location / {
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Cookie "";
        proxy_pass https://k8s_server;
        proxy_ssl_server_name on; proxy_ssl_name $host; proxy_ssl_verify off;
    }
}
server {
    listen 8464; server_name _;
    location / {
        include {D}/headers.conf;
        include {D}/proxy_headers.conf;
        proxy_pass https://k8s_server;
        proxy_ssl_server_name on; proxy_ssl_name $host; proxy_ssl_verify off;
    }
}
server {
    listen 8465; server_name _;
    location / {
        proxy_set_header Host $host;
        proxy_set_header Cookie "";
        proxy_pass https://k8s_server;
        proxy_ssl_server_name on; proxy_ssl_name $host; proxy_ssl_verify off;
    }
}
""".replace("{D}", D)

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, port=PORT, username=NG.get("user"), password=NG.get("password"),
          timeout=20, banner_timeout=30, auth_timeout=30)


def run(cmd, timeout=45):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    return o.read().decode("utf-8", "replace").strip(), e.read().decode("utf-8", "replace").strip()


PORTS = [(8460, "完全复刻(含两个include+空Cookie)"),
         (8461, "只 include headers.conf"),
         (8462, "只 include proxy_headers.conf"),
         (8463, "手写4个头(不用include)"),
         (8464, "两个include但不空Cookie"),
         (8465, "只 Host+空Cookie")]
try:
    b64 = base64.b64encode(PROBE_CONF.encode("utf-8")).decode()
    wcmd = "printf '%s' '" + b64 + "' | base64 -d > " + PROBE + " && wc -c " + PROBE
    print("写入:", run(wcmd)[0])
    out, err = run("/usr/local/nginx/sbin/nginx -t 2>&1")
    if "test is successful" not in (out + err):
        print("[ABORT]", out[:400])
        raise SystemExit(1)
    run("/usr/local/nginx/sbin/nginx -s reload 2>&1")
    time.sleep(2)
    print("=== 结果 ===")
    for port, desc in PORTS:
        cmd = ("curl -s -o /dev/null -w '%{http_code}' --max-time 10 "
               "-H 'Host: opengaussmobile.space.com' http://203.0.113.1:" + str(port) + "/")
        out, err = run(cmd, timeout=30)
        print("   %-5d %-36s -> %s" % (port, desc, (out or err).strip()[:40]))
finally:
    run("rm -f %s" % PROBE)
    run("/usr/local/nginx/sbin/nginx -t 2>&1 >/dev/null && /usr/local/nginx/sbin/nginx -s reload 2>&1")
    time.sleep(1)
    print("清理完成，残留:", run("ss -ltn 2>/dev/null | grep -c ':846'")[0] or "0")
    c.close()
print("DONE")
