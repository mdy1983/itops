"""收尾：修正路径穿越规则 + location.conf 归位 parts/ + 抽查既有站点。"""
import base64
import json
import time

import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
HOST, PORT = NG["host"], int(NG.get("port") or 22)
SITE = "/usr/local/nginx/virtual/opengaussmobile-space-com.conf"
PARTS = "/usr/local/nginx/conf/parts"
STAMP = time.strftime("%Y%m%d_%H%M%S")

LOC_CONF = """# 通用 location 片段（opengaussmobile 引入）
# 故意留空：本文件被 include 到 server 块内，任何 location 规则都会
#       抢先于主 location / 匹配，可能导致前端静态资源被本地拦截。
# 如需补充规则，请先确认与站点其它 location 不冲突。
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
    cmd = "printf '%s' '" + b64 + "' | base64 -d > " + path + " && wc -c " + path
    return run(cmd, timeout=60)


try:
    print("=== 1. location.conf 归位到 parts/ ===")
    print("  ", put(PARTS + "/location.conf", LOC_CONF)[0])
    run("cp -a /usr/local/nginx/conf/conf.d/location.conf "
        "/usr/local/nginx/conf/conf.d/location.conf.bak-%s 2>/dev/null; "
        "rm -f /usr/local/nginx/conf/conf.d/location.conf" % STAMP)
    print("  conf.d 现有:", run("ls /usr/local/nginx/conf/conf.d/")[0][:200])

    print("=== 2. 修正站点配置：include 路径 + 路径穿越规则 ===")
    src = run("cat %s" % SITE)[0]
    src = src.replace("include /usr/local/nginx/conf/conf.d/location.conf;",
                      "include %s/location.conf;" % PARTS)
    # 路径穿越：原 "\.\.;/" 未命中（nginx 规范化后 ..; 形态不总带 /），放宽为匹配任意位置的 ..;
    old_rule = 'location ~* "\\.\\.;/" {'
    new_rule = ('location ~* "\\\\.\\\\.;" {        # 放宽：匹配任意位置的 ..;（原规则要求其后必须是 "/"）\n'
                '        # 注：原写法 "\\.\\.;/" 在 nginx URI 规范化后不一定命中，实测 ..;/ 未被拦\n'
                '        #     故放宽为 \\.\\.;，覆盖 ..;/ 与 ..;xxx 两种形态。')
    hit = src.count(old_rule)
    print("  路径穿越规则锚点命中:", hit)
    if hit != 1:
        # 兼容锚点被转义的情况
        old_rule2 = 'location ~* "\\.\\.;/" {'
        print("  备用锚点命中:", src.count(old_rule2))
        if src.count(old_rule2) == 1:
            old_rule, new_rule = old_rule2, new_rule.replace("\\\\.\\\\.;/", "\\\\.\\\\.;")
            hit = 1
    if hit != 1:
        print("  [ABORT] 未定位到路径穿越规则，人工确认")
        print("\n".join([l for l in src.split("\n") if "..;" in l or "location ~" in l][:12]))
        raise SystemExit(1)
    src = src.replace(old_rule, new_rule, 1)
    run("cp -a %s %s.bak-%s" % (SITE, SITE, STAMP))
    b64 = base64.b64encode(src.encode("utf-8")).decode()
    print("  写入:", run("printf '%s' '" + b64 + "' | base64 -d > " + SITE + " && wc -c " + SITE)[0])

    print("=== 3. nginx -t + reload ===")
    out, err = run("/usr/local/nginx/sbin/nginx -t 2>&1")
    if "test is successful" not in (out + err):
        print("  [ABORT]", out[:500])
        run("cp -a %s.bak-%s %s" % (SITE, STAMP, SITE))
        raise SystemExit(1)
    print("  语法 OK")
    run("/usr/local/nginx/sbin/nginx -s reload 2>&1")
    time.sleep(2)

    print("=== 4. 本站点验证 ===")
    R = "opengaussmobile.space.com"
    tests = [
        ("主站 /", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 --resolve " + R +
         ":443:203.0.113.1 https://" + R + "/"),
        ("简单 ..;/ → 期望403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 --resolve " + R +
         ":443:203.0.113.1 https://" + R + "/a/..;/b"),
        ("长路径 ..;/ → 期望403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 --resolve " + R +
         ":443:203.0.113.1 https://" + R + "/ubmp-gateway/portal/v1/..;/actuator"),
        ("druid → 403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 --resolve " + R +
         ":443:203.0.113.1 https://" + R + "/x/druid/login.html"),
        ("actuator → 403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 --resolve " + R +
         ":443:203.0.113.1 https://" + R + "/actuator/env"),
        (".env → 403", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 --resolve " + R +
         ":443:203.0.113.1 https://" + R + "/.env"),
        ("monitoring 带认证 → 200", "curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 "
         "-u monitoring:Og7mQp2xK9vL4rTb --resolve " + R + ":443:203.0.113.1 https://" + R + "/monitoring-nginx-60/"),
    ]
    for name, cmd in tests:
        out, err = run(cmd, timeout=40)
        print("   %-26s -> %s" % (name, (out or err).strip()[:40]))

    print("=== 5. 抽查既有站点未受影响 ===")
    for dom in ("dev.example.com", "codeless.spaceicloud.com", "message-channel-sit.space.com"):
        cmd = ("curl -k -s -o /dev/null -w '%{http_code}' --max-time 10 --resolve " + dom +
               ":443:203.0.113.1 https://" + dom + "/")
        out, err = run(cmd, timeout=30)
        print("   %-34s -> %s" % (dom, (out or err).strip()[:30]))
    print("   nginx 进程:", run("ps -ef | grep '[n]ginx: master' | wc -l")[0])
    print("   监听端口数 80/443:", run("ss -ltn 2>/dev/null | grep -cE ':80 |:443 '")[0])
finally:
    c.close()
print("FINAL_DONE")
