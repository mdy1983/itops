"""收尾取证：403/302 的来源、路径穿越拦截是否生效、WebSocket Origin 判定。"""
import json
import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(NG["host"], port=int(NG.get("port") or 22), username=NG.get("user"),
          password=NG.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)


def run(cmd, timeout=45):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    return o.read().decode("utf-8", "replace").strip(), e.read().decode("utf-8", "replace").strip()


R = "opengaussmobile.space.com"
try:
    print("=== 1. 各类拦截的响应头(看 Server/upstream) ===")
    for label, path, extra in (
        ("路径穿越 ..;/", "/ubmp-gateway/portal/v1/..;/actuator", ""),
        ("简单 ..;/", "/a/..;/b", ""),
        ("druid", "/x/druid/login.html", ""),
        (".env", "/.env", ""),
        ("actuator", "/actuator/env", ""),
    ):
        cmd = ("curl -k -s -o /dev/null -D - --max-time 10 --resolve " + R + ":443:203.0.113.1 "
               " https://" + R + path + " " + extra + " | head -3")
        out, err = run(cmd, timeout=30)
        print("   %-18s %s" % (label, (out or err).replace("\n", " | ")[:150]))

    print("=== 2. WebSocket Origin：带/不带 Origin 的对比 ===")
    for label, extra in (("带合法Origin", "-H 'Origin: https://opengaussmobile.spaceicloud.com'"),
                         ("带非法Origin", "-H 'Origin: https://evil.example.com'"),
                         ("不带Origin", "")):
        cmd = ("curl -k -s -o /dev/null -D - --max-time 10 " + extra +
               " --resolve " + R + ":443:203.0.113.1 https://" + R + "/socket.io/ | head -3")
        out, err = run(cmd, timeout=30)
        print("   %-14s %s" % (label, (out or err).replace("\n", " | ")[:150]))

    print("=== 3. 直连后端同样请求(对照,看是否后端自身行为) ===")
    for label, path, extra in (("后端 ..;/", "/ubmp-gateway/portal/v1/..;/actuator", ""),
                               ("后端 socket.io 合法Origin", "/socket.io/",
                                "-H 'Origin: https://opengaussmobile.spaceicloud.com'"),
                               ("后端 socket.io 无Origin", "/socket.io/", "")):
        cmd = ("curl -k -s -o /dev/null -D - --max-time 10 " + extra +
               " --resolve " + R + ":443:192.0.2.60 https://" + R + path + " | head -3")
        out, err = run(cmd, timeout=30)
        print("   %-26s %s" % (label, (out or err).replace("\n", " | ")[:150]))

    print("=== 4. access log 中该站点最近记录的 upstream_status ===")
    out, _ = run("tail -500 /usr/local/nginx/logs/json_access.log 2>/dev/null | "
                 "grep -a 'opengaussmobile' | tail -6 | "
                 "sed 's/.*\"url\":/url:/; s/,\"http_referer.*\"status\":/ status=/; "
                 "s/,\"size_bytes.*\"upstream_addr\":/ upstream=/; s/,\"upstream_cache_status.*//' | cut -c1-260")
    print(out[:1600])
finally:
    c.close()
print("DONE")
