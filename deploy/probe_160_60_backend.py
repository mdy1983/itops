"""部署前探测：160.60:443 的 SNI 行为 / 默认响应 / grafana:30000 跳转目标。"""
import json
import paramiko

NG = json.load(open(r"C:\ITops\mon-platform\conf\config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(NG["host"], port=int(NG.get("port") or 22), username=NG.get("user"),
          password=NG.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)

CMDS = [
    ("160.60:443 默认(无SNI) 响应头",
     "curl -k -s -o /dev/null -D - --max-time 8 https://192.0.2.60/ 2>&1 | head -12"),
    ("160.60:443 带 SNI opengaussmobile.space.com 响应头",
     "curl -k -s -o /dev/null -D - --max-time 8 --resolve opengaussmobile.space.com:443:192.0.2.60 "
     "https://opengaussmobile.space.com/ 2>&1 | head -12"),
    ("160.60:443 带 SNI opengaussmobile.spaceicloud.com 响应头",
     "curl -k -s -o /dev/null -D - --max-time 8 --resolve opengaussmobile.spaceicloud.com:443:192.0.2.60 "
     "https://opengaussmobile.spaceicloud.com/ 2>&1 | head -12"),
    ("两个 SNI 的 body 是否一致(长度+前80字符)",
     "a=$(curl -k -s --max-time 8 https://192.0.2.60/ | wc -c); "
     "b=$(curl -k -s --max-time 8 --resolve opengaussmobile.space.com:443:192.0.2.60 "
     "https://opengaussmobile.space.com/ | wc -c); echo \"default=$a withSNI=$b\"; "
     "curl -k -s --max-time 8 https://192.0.2.60/ | head -c 100 | tr -d '\\n'; echo"),
    ("grafana 30000 跳转目标",
     "curl -s -o /dev/null -D - --max-time 8 http://192.0.2.60:30000/ 2>&1 | grep -i '^location\\|^HTTP' | head -4"),
    ("9113 prometheus 校验",
     "curl -s -o /dev/null -w 'http=%{http_code}\\n' --max-time 8 http://192.0.2.60:9113/ | head -1"),
    ("160.60:443 常见路径探测",
     "for u in /kube-admin/grafana/ /monitoring-nginx-60/ /socket.io/ /druid/login.html /.env /actuator/env; do "
     "echo -n \"$u -> \"; curl -k -s -o /dev/null -w '%{http_code}\\n' --max-time 6 "
     "--resolve opengaussmobile.space.com:443:192.0.2.60 https://opengaussmobile.space.com$u; done"),
]
try:
    for t, cmd in CMDS:
        print("=== %s ===" % t, flush=True)
        _, o, e = c.exec_command(cmd, timeout=60)
        out = o.read().decode("utf-8", "replace").strip()
        err = e.read().decode("utf-8", "replace").strip()
        print(out[:1500] if out else "(无输出)", flush=True)
        if err:
            print("  [err] " + err[:200], flush=True)
        print(flush=True)
finally:
    c.close()
print("PROBE_DONE")
