import json
import paramiko

ng = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["nginx"]
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(ng["host"], port=int(ng.get("port") or 22), username=ng.get("user"),
          password=ng.get("password"), timeout=20, banner_timeout=30, auth_timeout=30)
FILES = [
    "/usr/local/nginx/virtual/2026-dev/kuboard-dev.conf",
    "/usr/local/nginx/virtual/new-sit-devops.conf",
    "/usr/local/nginx/conf/conf.d/iot-manager.conf",
]
try:
    for f in FILES:
        print("========== %s ==========" % f, flush=True)
        _, o, e = c.exec_command("cat %s 2>/dev/null" % f, timeout=40)
        out = o.read().decode("utf-8", "replace")
        print(out[:4000], flush=True)
        print(flush=True)
finally:
    c.close()
print("DONE")
