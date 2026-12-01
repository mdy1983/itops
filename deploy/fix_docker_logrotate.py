# -*- coding: utf-8 -*-
"""防止 Docker 容器日志再次撑满系统盘（2026-11-09）。

1) /etc/logrotate.d/docker-containers：容器 json 日志超过 500M 即轮转，保留 3 份，
   copytruncate 保证容器已打开的文件句柄不中断。
2) /etc/cron.d/docker-logrotate：每 10 分钟检查一次（crond 已 active，logrotate.timer 未启用）。
3) /etc/docker/daemon.json：补 log-opts（json-file 100m×3），仅对**以后新建**的容器生效；
   本次不重启 docker，避免影响在跑的业务容器。
"""
import io, json, os, subprocess, time

DAEMON = "/etc/docker/daemon.json"
LOGR = "/etc/logrotate.d/docker-containers"
CRON = "/etc/cron.d/docker-logrotate"

LOGR_CONF = """# Docker json-file 容器日志轮转（2026-11-09，防止 hertzbeat 高频日志撑满系统盘）
/var/lib/docker/containers/*/*-json.log {
    size 500M
    rotate 3
    missingok
    notifempty
    copytruncate
    compress
    delaycompress
    su root root
}
"""

CRON_CONF = """SHELL=/bin/sh
PATH=/usr/sbin:/usr/bin:/sbin:/bin
# 每 10 分钟检查容器日志大小，超过 500M 立即轮转（独立状态文件，不与系统 logrotate 冲突）
*/10 * * * * root /usr/sbin/logrotate -s /var/lib/logrotate/docker-containers.status /etc/logrotate.d/docker-containers >/dev/null 2>&1
"""

# 1) logrotate
io.open(LOGR, "w", encoding="utf-8").write(LOGR_CONF)
os.chmod(LOGR, 0o644)
print("[OK] wrote", LOGR)

# 2) cron
io.open(CRON, "w", encoding="utf-8").write(CRON_CONF)
os.chmod(CRON, 0o644)
print("[OK] wrote", CRON)

# 3) daemon.json（保留原有 registry-mirrors，只补日志选项）
d = json.load(io.open(DAEMON, encoding="utf-8"))
bak = DAEMON + ".bak-logopts-%d" % int(time.time())
io.open(bak, "w", encoding="utf-8").write(json.dumps(d, ensure_ascii=False, indent=2))
d["log-driver"] = "json-file"
d["log-opts"] = {"max-size": "100m", "max-file": "3"}
io.open(DAEMON, "w", encoding="utf-8").write(json.dumps(d, ensure_ascii=False, indent=2) + "\n")
print("[OK] daemon.json ->", json.dumps(d, ensure_ascii=False))
print("[BAK]", bak)

# 4) 语法校验（debug 模式，不实际轮转）
p = subprocess.run(["logrotate", "-d", LOGR], capture_output=True, text=True, timeout=30)
err = [l for l in (p.stdout + p.stderr).splitlines() if "error" in l.lower()]
print("logrotate -d rc=%d errors=%d" % (p.returncode, len(err)))
for l in err[:5]:
    print("  ", l)
print("DONE")
