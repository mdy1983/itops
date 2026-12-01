# -*- coding: utf-8 -*-
"""apply_mute_remote.py — 把「告警静音」部署到 161.200（展厅巡检侧）。

做了三件事（幂等、可重复执行）：
  1. 上传本地 monitor_alert.py → /opt/exh-monitor/monitor_alert.py（自动备份旧文件）
  2. 写 /opt/exh-monitor/data/alert_mute.json（{"dates": [...], "reason": ...}）
  3. py_compile 校验 + `systemctl restart exh-monitor` + 打印服务状态

只拦**钉钉推送**，监控/截图/报表/平台上报照常；到日期自动失效，无需手工恢复。

用法：
    MON_PWD=xxx python tools/apply_mute_remote.py                       # 默认静音今天
    MON_PWD=xxx python tools/apply_mute_remote.py --date=2026-10-01     # 静音单日
    MON_PWD=xxx python tools/apply_mute_remote.py --range=2026-10-01:2026-10-07 --aio
    MON_PWD=xxx python tools/apply_mute_remote.py --dates=10-01,10-02   # 逗号分隔
    MON_PWD=xxx python tools/apply_mute_remote.py --clear               # 立即解除（清空 dates）
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys

for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(k, None)

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import paramiko  # noqa: E402

HOST = os.environ.get("MON_HOST", "192.0.2.200")
USER = os.environ.get("MON_USER", "root")
PWD = os.environ.get("MON_PWD", "")
REMOTE_DIR = "/opt/exh-monitor"
REMOTE_MOD = REMOTE_DIR + "/monitor_alert.py"
REMOTE_MUTE = REMOTE_DIR + "/data/alert_mute.json"


def arg(name, default=None):
    for a in sys.argv[1:]:
        if a.startswith("--%s=" % name):
            return a.split("=", 1)[1]
    return default


def run(cli, cmd, timeout=90):
    _, out, err = cli.exec_command(cmd, timeout=timeout)
    so = out.read().decode("utf-8", "replace")
    se = err.read().decode("utf-8", "replace")
    rc = out.channel.recv_exit_status()
    return rc, so, se


AIO_DIR = "/opt/h3c-monitor/aio"
AIO_MUTE = "/opt/h3c-monitor/data/alert_mute.json"


def aio_apply(cli, sftp, payload) -> None:
    """给 h3c-aio（交换机/服务器/空调告警）打静音补丁 + 写开关 + 重启服务。"""
    patch_local = os.path.join(BASE, "deploy", "_patch_h3c_mute.py")
    if not os.path.isfile(patch_local):
        print("!! 补丁脚本缺失：%s" % patch_local)
        return
    with open(patch_local, "rb") as fh:
        data = fh.read()
    with sftp.open("/tmp/_patch_h3c_mute.py", "wb") as rf:
        rf.write(data)
    rc, so, se = run(cli, "python3 /tmp/_patch_h3c_mute.py")
    print("[aio 补丁 rc=%d] %s%s" % (rc, so.strip(), se.strip()))
    with sftp.open(AIO_MUTE, "wb") as rf:
        rf.write(json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"))
    print("已写入 %s -> %s" % (AIO_MUTE, json.dumps(payload, ensure_ascii=False)))
    rc, so, se = run(cli, "python3 -m py_compile %s/main.py && echo COMPILE_OK" % AIO_DIR)
    print("[aio 校验 rc=%d] %s%s" % (rc, so.strip(), se.strip()))
    rc, so, se = run(cli, "systemctl restart h3c-aio && sleep 6 && systemctl is-active h3c-aio")
    print("[重启 h3c-aio rc=%d] %s%s" % (rc, so.strip(), se.strip()))
    rc, so, se = run(cli, "journalctl -u h3c-aio -n 5 --no-pager | tail -5")
    print("--- aio 最近日志 ---\n%s" % so)


def parse_dates() -> list:
    """--dates=2026-10-01,2026-10-02  |  --range=2026-10-01:2026-10-07  |  --date=YYYY-MM-DD"""
    raw = arg("dates")
    if raw:
        return [d.strip() for d in raw.split(",") if d.strip()]
    rg = arg("range")
    if rg and ":" in rg:
        s, e = rg.split(":", 1)
        cur = dt.date.fromisoformat(s.strip())
        end = dt.date.fromisoformat(e.strip())
        out = []
        while cur <= end:
            out.append(cur.isoformat())
            cur += dt.timedelta(days=1)
        return out
    return [arg("date", dt.datetime.now().strftime("%Y-%m-%d"))]


PLAT_DIR = "/opt/mon-platform"
PLAT_MUTE = PLAT_DIR + "/data/alert_mute.json"


def platform_apply(cli, sftp, payload) -> None:
    """给平台侧 mon_alert.push_pending()（网页告警中心的机器人侧）打静音补丁。

    只静音告警推送，不动 send_markdown / send_action_card → 每日日报等非告警消息照常。
    采集器每分钟新进程，改完自动生效，无需重启。
    """
    patch_local = os.path.join(BASE, "deploy", "_patch_mon_alert_mute.py")
    if not os.path.isfile(patch_local):
        print("!! 补丁脚本缺失：%s" % patch_local)
        return
    with open(patch_local, "rb") as fh:
        data = fh.read()
    with sftp.open("/tmp/_patch_mon_alert_mute.py", "wb") as rf:
        rf.write(data)
    rc, so, se = run(cli, "python3 /tmp/_patch_mon_alert_mute.py")
    print("[平台补丁 rc=%d] %s%s" % (rc, so.strip(), se.strip()))
    with sftp.open(PLAT_MUTE, "wb") as rf:
        rf.write(json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"))
    print("已写入 %s -> %s" % (PLAT_MUTE, json.dumps(payload, ensure_ascii=False)))
    rc, so, se = run(cli, "python3 -m py_compile %s/mon_alert.py && echo COMPILE_OK" % PLAT_DIR)
    print("[平台校验 rc=%d] %s%s" % (rc, so.strip(), se.strip()))
    rc, so, se = run(cli, "cd %s && python3 -c \"import mon_alert as M; "
                          "print('TODAY=', repr(M.mute_reason())); "
                          "import datetime as dt; "
                          "print('10-01=', repr(M.mute_reason(now=dt.datetime(2026,10,1))))\""
                     % PLAT_DIR)
    print("[平台自检 rc=%d] %s%s" % (rc, so.strip(), se.strip()))
    print("（采集器每分钟新进程，无需重启；网页告警中心照常记录）")


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    clear = "--clear" in sys.argv
    dates = [] if clear else parse_dates()
    reason = arg("reason", "全天告警静音（用户要求：当天告警不推送钉钉）")
    payload = {"dates": dates, "reason": reason,
               "by": "SREQ", "created_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M")}

    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect(HOST, username=USER, password=PWD, timeout=15, banner_timeout=15,
                auth_timeout=15)
    sftp = cli.open_sftp()

    # 1) 上传模块（已确认远端除新增外与本地一致；先备份）
    local_mod = os.path.join(BASE, "monitor_alert.py")
    if os.path.isfile(local_mod):
        try:
            sftp.stat(REMOTE_MOD)
            ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            sftp.rename(REMOTE_MOD, "%s.bak-%s" % (REMOTE_MOD, ts))
            print("备份远端旧模块 -> .bak-%s" % ts)
        except (IOError, OSError):
            pass
        with open(local_mod, "rb") as fh:
            data = fh.read()
        with sftp.open(REMOTE_MOD, "wb") as rf:
            rf.write(data)
        print("已上传 monitor_alert.py（%d 字节）" % len(data))

    # 2) 写静音开关
    with sftp.open(REMOTE_MUTE, "wb") as rf:
        rf.write(json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"))
    print("已写入 %s -> %s" % (REMOTE_MUTE, json.dumps(payload, ensure_ascii=False)))

    # 3) 校验 + 重启
    rc, so, se = run(cli, "cd %s && python3 -m py_compile monitor_alert.py && echo COMPILE_OK "
                          "&& python3 -c \"import monitor_alert as M; print('MUTE_REASON=', repr(M.mute_reason()))\""
                     % REMOTE_DIR)
    print("[校验 rc=%d]\n%s%s" % (rc, so, se))
    rc, so, se = run(cli, "systemctl restart exh-monitor && sleep 6 && systemctl is-active exh-monitor")
    print("[重启 exh-monitor rc=%d] %s%s" % (rc, so.strip(), se.strip()))
    rc, so, se = run(cli, "journalctl -u exh-monitor -n 6 --no-pager | tail -6")
    print("--- 最近日志 ---\n%s" % so)

    if "--aio" in sys.argv:
        print()
        print("=" * 20, "h3c-aio（交换机/服务器/空调）", "=" * 20)
        aio_apply(cli, sftp, payload)

    if "--platform" in sys.argv:
        print()
        print("=" * 20, "mon-platform（网页告警中心的机器人侧）", "=" * 20)
        platform_apply(cli, sftp, payload)

    sftp.close()
    cli.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
