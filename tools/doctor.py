# -*- coding: utf-8 -*-
"""doctor.py — 自检：一条命令看清「网页打不开」到底是哪一环的问题。

检查项：
  1. 报表服务计划任务状态 / pythonw 进程
  2. 报表端口是否在监听
  3. 网页能否本地访问（203.0.113.1 与内网 IP）
  4. 防火墙入站规则
  5. 各监控目标的 VNC 端口连通性
"""
from __future__ import annotations

import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vnc_monitor as vm  # noqa: E402

OK = "✅"
BAD = "❌"
WARN = "⚠️"


def tcp(host: str, port: int, timeout: float = 3.0) -> bool:
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True
    except Exception:
        return False
    finally:
        s.close()


def http(url: str, timeout: float = 6.0):
    try:
        r = urllib.request.urlopen(url, timeout=timeout)
        return r.status, len(r.read())
    except Exception as e:
        return None, str(e)


def main() -> int:
    cfg = vm.load_config()
    rcfg = cfg.get("report", {})
    port = int(rcfg.get("port", 8080))
    ip = vm.local_ip()
    problems = []

    print("=" * 60)
    print("展厅大屏巡检 · 环境自检")
    print("=" * 60)

    # 1. 计划任务
    print("\n[1] 计划任务")
    for name in ("展厅大屏VNC巡检", "展厅大屏VNC巡检日报", "展厅大屏巡检报表服务",
                 "展厅大屏巡检问答机器人"):
        try:
            ps = (
                f'$t=Get-ScheduledTask -TaskName "{name}" -ErrorAction SilentlyContinue;'
                f'if($t){{"$($t.State)|"+((Get-ScheduledTaskInfo -TaskName "{name}").NextRunTime)}}'
                f'else{{"NONE"}}'
            )
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                               capture_output=True, text=True, timeout=40)
            out = (r.stdout or "").strip()
            if out and out != "NONE":
                print(f"  {OK} {name}: {out}")
            else:
                print(f"  {WARN} {name}: 未注册")
        except Exception as e:
            print(f"  {WARN} {name}: 查询失败 {e}")

    # 2. 端口监听
    print("\n[2] 报表端口")
    listening = tcp("203.0.113.1", port)
    print(f"  {OK if listening else BAD} 203.0.113.1:{port} "
          f"{'在监听' if listening else '没有监听'}")
    if not listening:
        problems.append(
            f"报表服务没在跑 → 运行 start_report_server.bat，"
            f"或 schtasks /Run /TN \"展厅大屏巡检报表服务\""
        )

    # 3. 网页访问
    print("\n[3] 网页访问")
    for host in ("203.0.113.1", ip):
        url = f"http://{host}:{port}/index.html"
        code, info = http(url)
        if code == 200:
            print(f"  {OK} {url} -> 200 ({info} bytes)")
        else:
            print(f"  {BAD} {url} -> {info}")
            if host == ip and listening:
                problems.append("内网 IP 访问失败，很可能是防火墙没放行端口")

    # 4. 防火墙
    print("\n[4] 防火墙入站规则")
    try:
        ps = (
            f'$r=Get-NetFirewallRule -DisplayName "展厅大屏巡检报表({port})" '
            f'-ErrorAction SilentlyContinue;'
            f'if($r){{"$($r.Enabled)|$($r.Action)|$($r.Profile)"}}else{{"NONE"}}'
        )
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=40)
        out = (r.stdout or "").strip()
        if out and out != "NONE":
            print(f"  {OK} 规则存在：展厅大屏巡检报表({port}) -> {out}")
        else:
            print(f"  {BAD} 没有放行 TCP {port} 的入站规则")
            problems.append(f"缺少防火墙规则 → 用管理员运行 install_task.bat 补上")
    except Exception as e:
        print(f"  {WARN} 检查失败：{e}")

    # 5. 目标连通性
    print("\n[5] 监控目标 VNC 端口")
    for t in cfg.get("targets", []):
        host = t.get("host", "")
        ok = tcp(host, 5900, timeout=3)
        print(f"  {OK if ok else BAD} {t.get('name')} ({host}:5900)")
        if not ok:
            problems.append(f"目标 {t.get('name')} ({host}) 的 VNC 端口不通")

    # 汇总
    print("\n" + "=" * 60)
    if problems:
        print("发现以下问题：")
        for i, p in enumerate(problems, 1):
            print(f"  {i}. {p}")
    else:
        print(f"{OK} 一切正常。报表地址：http://{ip}:{port}/index.html")
    print("=" * 60)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
