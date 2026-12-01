"""查证 ..;/ 为何未被拦，并改用 $request_uri（原始 URI）实现拦截。"""
import base64
import json
import time

import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
HOST, PORT = NG["host"], int(NG.get("port") or 22)
SITE = "/usr/local/nginx/virtual/opengaussmobile-space-com.conf"
STAMP = time.strftime("%Y%m%d_%H%M%S")
R = "opengaussmobile.space.com"

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(HOST, port=PORT, username=NG.get("user"), password=NG.get("password"),
          timeout=20, banner_timeout=30, auth_timeout=30)


def run(cmd, timeout=60):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    return o.read().decode("utf-8", "replace").strip(), e.read().decode("utf-8", "replace").strip()


def put(path, content):
    b64 = base64.b64encode(content.encode("utf-8")).decode()
    return run("printf '%s' '" + b64 + "' | base64 -d > " + path + " && wc -c " + path, timeout=60)


try:
    print("=== 1. 站点文件里 路径穿越规则 的实际文本 ===")
    out, _ = run("grep -n -B2 -A3 '\\.\\.;' %s" % SITE)
    print(out[:900])

    print("=== 2. nginx -T 生效后该规则的样子 ===")
    out, _ = run("/usr/local/nginx/sbin/nginx -T 2>/dev/null | grep -n -A3 '\\.\\.;' | head -12")
    print(out[:900])

    print("=== 3. access log 里 ..;/ 请求的实际 uri ===")
    out, _ = run("tail -300 /usr/local/nginx/logs/json_access.log 2>/dev/null | grep -a '\\.\\.;' | tail -3 | cut -c1-320")
    print(out[:900])

    print("=== 4. 改用 $request_uri 拦截（原始 URI，不受规范化影响）===")
    src = run("cat %s" % SITE)[0]
    lines = src.split("\n")
    out_lines = []
    i = 0
    replaced = 0
    while i < len(lines):
        ln = lines[i]
        if "location ~*" in ln and "..;" in ln:
            out_lines.append("    # 路径穿越拦截：改用 $request_uri（原始 URI）。")
            out_lines.append("    # 注：nginx 在匹配 location 前会规范化 URI（..; 被折叠），")
            out_lines.append("    #     因此 location 正则无法命中，这里用 $request_uri 判定。")
            out_lines.append("    if ($request_uri ~* \"\\.\\.;\") {")
            out_lines.append("        return 403;")
            out_lines.append("    }")
            # 跳过原来的 location 块（3 行：location / { return 403; }）
            j = i
            depth = 0
            while j < len(lines):
                out_lines_marker = lines[j]
                j += 1
                depth += out_lines_marker.count("{") - out_lines_marker.count("}")
                if depth <= 0:
                    break
            replaced += 1
            i = j
            continue
        out_lines.append(ln)
        i += 1
    src2 = "\n".join(out_lines)
    print("  替换块数:", replaced)
    if replaced != 1:
        print("  [ABORT] 未唯一定位")
        raise SystemExit(1)
    run("cp -a %s %s.bak-%s" % (SITE, SITE, STAMP))
    print("  写入:", put(SITE, src2)[0])

    print("=== 5. nginx -t + reload ===")
    out, err = run("/usr/local/nginx/sbin/nginx -t 2>&1")
    if "test is successful" not in (out + err):
        print("  [ABORT]", out[:500])
        run("cp -a %s.bak-%s %s" % (SITE, STAMP, SITE))
        raise SystemExit(1)
    print("  语法 OK")
    run("/usr/local/nginx/sbin/nginx -s reload 2>&1")
    time.sleep(2)

    print("=== 6. 验证 ===")
    tests = [("主站 / → 200", "https://" + R + "/"),
             ("简单 ..;/ → 403", "https://" + R + "/a/..;/b"),
             ("长路径 ..;/ → 403", "https://" + R + "/ubmp-gateway/portal/v1/..;/actuator"),
             ("正常路径 → 200", "https://" + R + "/index.html"),
             ("druid → 403", "https://" + R + "/x/druid/login.html"),
             ("actuator → 403", "https://" + R + "/actuator/env"),
             (".env → 403", "https://" + R + "/.env"),
             ("swagger → 403", "https://" + R + "/swagger-ui.html"),
             ("monitoring 带认证 → 200", "https://" + R + "/monitoring-nginx-60/")]
    for name, url in tests:
        extra = "-u monitoring:Og7mQp2xK9vL4rTb " if "monitoring" in name else ""
        cmd = ("curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 " + extra +
               "--resolve " + R + ":443:203.0.113.1 " + url)
        out, err = run(cmd, timeout=40)
        print("   %-26s -> %s" % (name, (out or err).strip()[:30]))
finally:
    c.close()
print("DONE")
