"""取 163.50 上两个典型完整站点配置，作为新站点模板参考。"""
import json
import paramiko

ng = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(ng["host"], port=int(ng.get("port") or 22), username=ng.get("user"),
          password=ng.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)
CMDS = [
    ("nginx 目录软链关系",
     "ls -ld /usr/local/nginx /usr/local/nginx-1.22.0 2>/dev/null; readlink -f /usr/local/nginx"),
    ("一个多 location 的完整站点(全文)",
     "for f in /usr/local/nginx/virtual/codeless.spaceicloud.com.conf "
     "/usr/local/nginx/virtual/aiagentfacade-sit.space.com.conf "
     "/usr/local/nginx/virtual/tx-app.space.com.conf; do "
     "if [ -f $f ]; then echo \"--- FILE=$f ---\"; cat $f; echo; fi; done | head -120"),
    ("含 include conf.d 的站点样例",
     "grep -rln 'include conf.d\\|include /usr/local/nginx/conf/conf.d' /usr/local/nginx/virtual 2>/dev/null | head -5"),
    ("proxy_headers/headers 类似文件(按内容特征找)",
     "timeout 20 grep -rln 'proxy_set_header X-Forwarded-Proto' /usr/local/nginx/conf /usr/local/nginx/virtual 2>/dev/null | head -8"),
    ("是否有 80 端口的 server 样例",
     "grep -rl 'listen.*80;' /usr/local/nginx/virtual/*.conf 2>/dev/null | head -3"),
]
try:
    for title, cmd in CMDS:
        print("=== %s ===" % title, flush=True)
        _, o, e = c.exec_command(cmd, timeout=45)
        out = o.read().decode("utf-8", "replace").strip()
        err = e.read().decode("utf-8", "replace").strip()
        print(out[:3000] if out else "(无输出)", flush=True)
        if err:
            print("   [err] " + err[:200], flush=True)
        print(flush=True)
finally:
    c.close()
print("DONE")
