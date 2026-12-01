"""测试已上线的探针端口并清理。"""
import json
import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(NG["host"], port=int(NG.get("port") or 22), username=NG.get("user"),
          password=NG.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)


def run(cmd, timeout=40):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    return o.read().decode("utf-8", "replace").strip(), e.read().decode("utf-8", "replace").strip()


PORTS = [(8443, "A 直连IP 无upstream"), (8444, "B upstream 现状"),
         (8445, "C upstream 不清Cookie"), (8446, "D upstream 只留Host"),
         (8447, "E upstream 清Accept-Encoding"), (8448, "F 走http:80"),
         (8449, "G upstream+ssl_name+http1.1")]
try:
    print("=== 探针端口结果 ===")
    for port, desc in PORTS:
        cmd = ("curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
               "-H 'Host: opengaussmobile.space.com' https://203.0.113.1:" + str(port) + "/")
        out, err = run(cmd, timeout=30)
        print("   %-5d %-30s -> %s" % (port, desc, (out or err).strip()[:40]))

    print("=== 直连后端的请求头组合 ===")
    cases = [
        ("带空Cookie", "-H 'Cookie: '"),
        ("不带Cookie", ""),
        ("带Accept-Encoding: gzip", "-H 'Accept-Encoding: gzip'"),
        ("带UA+Accept", "-H 'User-Agent: curl/7.29.0' -H 'Accept: */*'"),
        ("带UA+Accept+空Cookie", "-H 'User-Agent: curl/7.29.0' -H 'Accept: */*' -H 'Cookie: '"),
    ]
    for label, extra in cases:
        cmd = ("curl -k -s -o /dev/null -w '%{http_code}' --max-time 8 " + extra +
               " -H 'Host: opengaussmobile.space.com' https://192.0.2.60/")
        out, err = run(cmd, timeout=30)
        print("   %-26s -> %s" % (label, (out or err).strip()[:40]))

    print("=== 清理探针 ===")
    run("rm -f /usr/local/nginx/virtual/_tmp-probe-opengauss.conf")
    run("/usr/local/nginx/sbin/nginx -t 2>&1 >/dev/null && /usr/local/nginx/sbin/nginx -s reload 2>&1")
    time.sleep(1)
    out, _ = run("ss -ltn 2>/dev/null | grep -c ':844'")
    print("   残留 844x 监听数:", out or "0")
finally:
    c.close()
print("DONE")
