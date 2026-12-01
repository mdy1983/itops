# -*- coding: utf-8 -*-
"""开机后（或登录后）一键自检 + 拉起 VNC 巡检相关程序。

为什么需要它：本机重启/迁移后，VNC 巡检要能跑起来必须三件事同时就位 ——
  ① 有人登录出一个**桌面会话**（VNC Viewer 窗口与 `vncviewer -screenshot` 都依赖图形会话）
  ② 计划任务「展厅大屏VNC巡检」处于启用状态、且当前在巡检时间窗内（每 5 分钟一轮）
  ③ 「报表服务」「问答机器人」两个常驻进程在跑
本脚本把这三件事一次查清、尽量自动补齐，并输出一份可读报告。

用法：
    python tools/post_boot.py             # 自检 + 自动拉起（默认，几秒钟）
    python tools/post_boot.py --probe     # 额外做一次真实 VNC 抓屏，验证整条链路（约 30~60s，失败会重试）
    python tools/post_boot.py --round     # 额外立即跑一轮完整巡检（按正常规则判断与告警）
    python tools/post_boot.py --notify    # 把自检结论发一份到钉钉群

退出码：0 = 关键项全部通过；1 = 有需要人工处理的项。
"""
from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

import vnc_monitor as vm                                          # noqa: E402
import monitor_alert as alerting                                  # noqa: E402

LOG_PATH = BASE_DIR / "logs" / "post_boot.log"
# 2026-09-30 巡检/报表迁回本机后，实际启用的是带「-本机」后缀的任务；
# 无后缀的两个旧任务已 Disabled，自检必须按新任务名判断，否则会一直误报"未启用"。
TASK_MAIN = "展厅大屏VNC巡检-本机"
TASK_SVC = "展厅大屏巡检报表服务-本机"
TASK_BOT = "展厅大屏巡检问答机器人"

OK, WARN, BAD, INFO = "✅", "⚠️ ", "❌", "•"
RESULTS: list = []


def say(level: str, text: str) -> None:
    line = "%s %s" % (level, text)
    print(line, flush=True)
    RESULTS.append((level, text))


def log_line(text: str) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), text))
    except Exception:                                              # noqa: BLE001
        pass


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def fmt_ps_date(v) -> str:
    """把序列化后的日期（形如 /Date(1789905600000)/）转成本地时间字符串。"""
    import re as _re
    m = _re.search(r"/Date\((\d+)\)/", str(v or ""))
    if not m:
        return str(v or "-") or "-"
    try:
        return dt.datetime.fromtimestamp(int(m.group(1)) / 1000).strftime("%m-%d %H:%M")
    except Exception:                                              # noqa: BLE001
        return str(v)


def ps_json(script: str, timeout: int = 60):
    """跑一段 PowerShell 并把 JSON 结果读回来（本机 schtasks.exe 被安全策略拉黑）。

    注意：中文 Windows 的 PowerShell 默认按 GBK 输出，直接 text=True 会解码报错，
    所以这里收字节再按 UTF-8/GBK 兜底解码。
    """
    cmd = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
           "$OutputEncoding=[Text.Encoding]::UTF8; ") + script
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                            "-ExecutionPolicy", "Bypass", "-Command", cmd],
                           capture_output=True, timeout=timeout)
        raw = r.stdout or b""
        if not raw.strip():
            return None
        for enc in ("utf-8", "gbk"):
            try:
                out = raw.decode(enc).strip()
                break
            except UnicodeDecodeError:
                continue
        else:
            out = raw.decode("utf-8", "replace").strip()
        if not out:
            return None
        return json.loads(out)
    except Exception:                                              # noqa: BLE001
        return None


TASKS_DIR = Path(r"C:\Windows\System32\Tasks")


def task_info_xml(name: str):
    """兜底：直接读任务定义文件（UTF-16）。PowerShell 不可用时用。

    Task Scheduler 把「任务被禁用」写成 <Enabled>false</Enabled>，据此判断。
    """
    p = TASKS_DIR / name
    if not p.exists():
        return None
    try:
        t = p.read_bytes().decode("utf-16", "replace")
    except Exception:                                              # noqa: BLE001
        return None
    flags = __import__("re").findall(r"<Enabled>(.*?)</Enabled>", t)

    def grab(tag):
        m = __import__("re").search(r"<%s>(.*?)</%s>" % (tag, tag), t)
        return m.group(1) if m else ""
    return {"state": "Disabled" if "false" in flags else "Ready",
            "cmd": grab("Command"), "args": grab("Arguments"),
            "interval": grab("Interval"), "days": grab("DaysOfWeek"),
            "start": grab("StartBoundary")}


# 新版 PowerShell 的 Get-ScheduledTask 会把 State 序列化成枚举数字
_TASK_STATE = {0: "Unknown", 1: "Disabled", 2: "Queued", 3: "Ready", 4: "Running"}


def task_state(name: str):
    """-> (状态, 来源)。查询不到时用任务定义文件兜底。"""
    v = ps_json("Get-ScheduledTask -TaskName '%s' | "
                "Select-Object -ExpandProperty State | ConvertTo-Json -Compress" % name)
    if isinstance(v, list):
        v = v[0] if v else None
    if isinstance(v, int) and not isinstance(v, bool):
        return _TASK_STATE.get(v, str(v)), "ps"
    if isinstance(v, str) and v:
        return v, "ps"
    fb = task_info_xml(name)
    if fb:
        return fb["state"], "xml"
    return "?", "none"


def task_last(name: str) -> dict:
    v = ps_json("$i = Get-ScheduledTaskInfo -TaskName '%s'; "
                "[pscustomobject]@{Last=$i.LastRunTime; Result=$i.LastTaskResult; "
                "Next=$i.NextRunTime} | ConvertTo-Json -Compress" % name)
    return v if isinstance(v, dict) else {}


def procs_matching(*needles: str) -> list:
    """列出命令行里包含任一关键字的进程 [(pid, cmd)]。"""
    v = ps_json("Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'pythonw.exe' "
                "-or $_.Name -eq 'python.exe' } | "
                "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
    if v is None:
        return []
    if isinstance(v, dict):
        v = [v]
    out = []
    for p in v:
        cmd = p.get("CommandLine") or ""
        if any(n.lower() in cmd.lower() for n in needles):
            out.append((p.get("ProcessId"), cmd))
    return out


def session_info() -> dict:
    """当前桌面会话信息：{ok, session_id, kind}。"""
    sid = ps_json("Get-Process explorer -ErrorAction SilentlyContinue | "
                  "Select-Object -First 1 -ExpandProperty SessionId")
    if isinstance(sid, list):
        sid = sid[0] if sid else None
    kind = "?"
    try:
        r = subprocess.run(["query", "user"], capture_output=True, timeout=20)
        raw = (r.stdout or b"").decode("gbk", "replace")
        for l in raw.splitlines():
            if ">" in l or "Active" in l or "运行中" in l or "已连接" in l:
                if "rdp" in l.lower() or "console" in l.lower():
                    kind = "RDP 远程桌面" if "rdp" in l.lower() else "本机控制台会话"
                    break
    except Exception:                                              # noqa: BLE001
        pass
    sk = (os.environ.get("SESSIONNAME") or "").upper()
    if sk.startswith("RDP"):
        kind = "RDP 远程桌面"
    elif sk.startswith("CONSOLE"):
        kind = "本机控制台会话"
    return {"ok": sid is not None and sid != "", "session_id": sid, "kind": kind}


def disk_free_gb(path: Path) -> float:
    try:
        return shutil.disk_usage(str(path)).free / (1024 ** 3)
    except Exception:                                              # noqa: BLE001
        return -1.0


def dingtalk(cfg: dict, title: str, lines: list) -> bool:
    al = cfg.get("alert", {}) or {}
    webhook = alerting.DingTalkWebhook(
        webhook_url=al.get("webhook_url", ""),
        secret=al.get("sign_secret", "") or "",
        at_mobiles=[],
    )
    if not webhook.enabled:
        return False
    try:
        return bool(webhook.send_markdown(title, "\n".join(lines)))
    except Exception:                                              # noqa: BLE001
        return False


# --------------------------------------------------------------------------
# 检查项
# --------------------------------------------------------------------------
def check_env(cfg: dict) -> None:
    now = dt.datetime.now()
    ip = vm.local_ip()
    say(INFO, "时间 %s ｜ 主机 %s ｜ 本机 IP %s" %
        (now.strftime("%Y-%m-%d %H:%M:%S"), os.environ.get("COMPUTERNAME", "?"), ip))
    sched = cfg.get("schedule", {}) or {}
    inwin = vm.within_window(cfg)
    reason = ""
    try:
        _, reason = vm.window_decision(cfg, now)
    except Exception:                                              # noqa: BLE001
        pass
    if inwin:
        say(OK, "巡检时间窗：**在窗口内**（每 %s 分钟自动跑一轮）%s"
            % (sched.get("interval_minutes", 5), (" ｜ " + reason) if reason else ""))
    else:
        say(WARN, "巡检时间窗：当前**不在窗口内**（%s ~ %s，周%s）%s —— "
                  "自动巡检要等到窗口开始；现在想立即巡一轮可双击 run_once.bat"
            % (sched.get("start"), sched.get("end"),
               "".join(str(d) for d in (sched.get("days") or [])),
               (" ｜ " + reason) if reason else ""))
    tgt = cfg.get("targets") or []
    say(INFO, "监控目标 %d 个 / 屏幕 %d 块" %
        (len(tgt), sum((t.get("screens") or 0) if isinstance(t.get("screens"), int)
                       else len(t.get("screens") or []) for t in tgt)))


def check_session() -> None:
    s = session_info()
    if s["ok"]:
        say(OK, "桌面会话：正常（会话 ID %s，%s）—— VNC 窗口能显示、截图可用"
            % (s["session_id"], s["kind"]))
    else:
        say(BAD, "桌面会话：**没有可用的登录会话**！VNC Viewer 与截图都需要图形会话。"
                 "请用 YOUR_USER 账号登录一次（RDP 或本机登录）。")


def check_viewer(cfg: dict) -> None:
    exe = Path(cfg.get("viewer_exe") or
               r"C:\Program Files\RealVNC\VNC Viewer\vncviewer.exe")
    if exe.exists():
        say(OK, "VNC Viewer：%s（窗口模式 %s）" % (exe.name, cfg.get("viewer_window_mode", "tiny")))
    else:
        say(BAD, "VNC Viewer 不存在：%s —— 迁移后路径可能变了，请改 config.json 的 viewer_exe" % exe)


def check_tasks() -> None:
    st, src = task_state(TASK_MAIN)
    note = "（PowerShell 不可用，按任务定义文件判断）" if src == "xml" else ""
    if st in ("Ready", "Running"):
        i = task_last(TASK_MAIN)
        extra = ("上次 %s，下次 %s" % (fmt_ps_date(i.get("Last")),
                                       fmt_ps_date(i.get("Next")))) if i else \
                ("触发器 %s 起，每 %s 重复" % (task_info_xml(TASK_MAIN) or {}).get("start", "-")
                 if src == "xml" else "")
        say(OK, "计划任务「%s」：%s %s%s" % (TASK_MAIN, st, extra, note))
    else:
        say(BAD, "计划任务「%s」状态=%s %s —— 自动巡检不会触发！"
                 "修复：双击 install_task.bat 重新注册，或 powershell -File install_task.ps1"
            % (TASK_MAIN, st, note))
    for name, label in ((TASK_SVC, "报表服务"), (TASK_BOT, "问答机器人")):
        st, src = task_state(name)
        if st in ("Ready", "Running"):
            say(INFO, "计划任务「%s」（%s）：%s" % (name, label, st))
        else:
            say(WARN, "计划任务「%s」（%s）：**%s** —— 该常驻程序不会自启，"
                      "需要就在「任务计划程序」里启用它，或双击对应 bat 手动起"
                 % (name, label, st))


def check_report(cfg: dict, autostart: bool = True) -> None:
    port = int((cfg.get("report") or {}).get("port", 8080))
    listening = vm._port_open("203.0.113.1", port)
    procs = procs_matching("report_server.py")
    if listening and procs:
        say(OK, "报表服务：已在跑（%s，进程 %d 个）" % (vm.report_base_url(cfg), len(procs)))
        return
    if listening and not procs:
        say(OK, "报表服务：端口 %d 已在监听（进程查询不可用，按端口判断）" % port)
        return
    if not autostart:
        say(BAD, "报表服务：端口 %d 没有监听，网页报表打不开" % port)
        return
    say(WARN, "报表服务：端口 %d 未监听，尝试自动拉起…" % port)
    try:
        if vm.ensure_report_server(cfg):
            time.sleep(3)
            ok = vm._port_open("203.0.113.1", port)
            say(OK if ok else BAD, "报表服务：%s" % ("已拉起并在监听" if ok else "拉起后仍不通"))
        else:
            say(BAD, "报表服务：拉起失败，双击 start_report_server.bat 看报错")
    except Exception as e:                                         # noqa: BLE001
        say(BAD, "报表服务：拉起异常 %s" % e)


def check_bot(cfg: dict) -> None:
    procs = procs_matching("dingtalk_bot.py")
    if procs:
        say(OK, "问答机器人：已在跑（进程 %d 个）" % len(procs))
        return
    st, _src = task_state(TASK_BOT)
    say(WARN if st not in ("Ready", "Running") else BAD,
        "问答机器人：**没有在跑**（计划任务状态 %s）—— 群里 @机器人 不会有人应答%s"
        % (st, "；需要就先启用该任务或双击 start_bot.bat" if st not in ("Ready", "Running")
           else "；可双击 start_bot.bat 手动起"))


def check_extras(cfg: dict) -> None:
    holder = vm.lock_holder()
    if holder:
        say(WARN, "巡检锁：被 PID %s 持有（若该进程已不存在，等 15 分钟会自动失效）" % holder)
    else:
        say(OK, "巡检锁：空闲")
    state = {}
    try:
        state = vm.load_state()
    except Exception:                                              # noqa: BLE001
        pass
    last = state.get("prev_gray_time") or ""
    if last:
        say(INFO, "上次采到画面：%s" % last)
    if state.get("last_daily_report"):
        say(INFO, "上次发日报：%s" % state.get("last_daily_report"))
    free = disk_free_gb(BASE_DIR)
    keep = ((cfg.get("storage") or {}).get("shots_keep_days", 7))
    if free < 0:
        say(INFO, "磁盘剩余：查询失败")
    elif free < 5:
        say(BAD, "磁盘剩余 %.1f GB —— 截图目录可能写不下（保留 %s 天）" % (free, keep))
    else:
        say(OK, "磁盘剩余 %.1f GB（截图保留 %s 天）" % (free, keep))


def check_probe(cfg: dict, retries: int = 3) -> bool:
    """真实抓一屏：打开 VNC 窗口并调用 -screenshot，验证整条链路。"""
    tgt = (cfg.get("targets") or [None])[0]
    if not tgt:
        say(WARN, "链路验证：配置里没有监控目标，跳过")
        return True
    tmp = vm.TMP_DIR / "post_boot_probe.png"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    for i in range(1, retries + 1):
        try:
            pid = vm.ensure_viewer(tgt, cfg, wait_seconds=30)
            if not pid:
                raise RuntimeError("打不开 VNC 窗口")
            if tmp.exists():
                tmp.unlink()
            if vm.request_screenshot(cfg.get("viewer_exe"), pid, tmp, timeout=90) and tmp.exists():
                say(OK, "链路验证：对「%s」抓屏成功（%d KB）—— VNC 巡检通道可用"
                    % (tgt.get("name"), tmp.stat().st_size // 1024))
                return True
            raise RuntimeError("截图文件未生成")
        except Exception as e:                                     # noqa: BLE001
            if i < retries:
                print("  链路验证第 %d 次失败（%s），20 秒后重试…" % (i, e), flush=True)
                time.sleep(20)
            else:
                say(BAD, "链路验证：对「%s」抓屏失败：%s —— "
                         "检查该屏电源/网络、VNC 服务是否在跑（logs/vnc_monitor.log 有细节）"
                    % (tgt.get("name"), e))
                return False
    return False


def run_round():
    """立即跑一轮完整巡检（等价 vnc_monitor.py --once --force）。"""
    say(INFO, "立即跑一轮完整巡检（会按正常规则判断与告警）…")
    try:
        r = subprocess.run([sys.executable, str(BASE_DIR / "vnc_monitor.py"),
                            "--once", "--force"],
                           cwd=str(BASE_DIR), capture_output=True, text=True, timeout=1800)
        if r.returncode == 0:
            say(OK, "立即巡检：完成（详见 logs/vnc_monitor.log 与网页报表）")
        else:
            say(BAD, "立即巡检：退出码 %s，输出末尾：%s"
                % (r.returncode, (r.stdout or r.stderr or "")[-300:]))
    except subprocess.TimeoutExpired:
        say(WARN, "立即巡检：超过 30 分钟未结束（可能目标太多/网络慢），已在后台继续")
    except Exception as e:                                         # noqa: BLE001
        say(BAD, "立即巡检：启动失败 %s" % e)


# --------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="开机后自检 + 拉起 VNC 巡检相关程序")
    ap.add_argument("--probe", action="store_true", help="做一次真实 VNC 抓屏验证链路")
    ap.add_argument("--round", action="store_true", help="立即跑一轮完整巡检")
    ap.add_argument("--notify", action="store_true", help="把结论发到钉钉群")
    ap.add_argument("--no-start", action="store_true", help="只检查，不自动拉起任何东西")
    args = ap.parse_args()

    print("=" * 72)
    print("展厅大屏 VNC 巡检 · 开机自检")
    print("=" * 72)
    log_line("=== 开机自检开始 %s ===" % dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    cfg = vm.load_config()
    check_env(cfg)
    check_session()
    check_viewer(cfg)
    check_tasks()
    check_report(cfg, autostart=not args.no_start)
    check_bot(cfg)
    check_extras(cfg)

    if args.probe:
        check_probe(cfg)
    if args.round:
        run_round()

    bad = [t for lv, t in RESULTS if lv == BAD]
    warn = [t for lv, t in RESULTS if lv == WARN]
    print("-" * 72)
    if not bad:
        print("结论：关键项全部通过 ✅  （提醒 %d 条）" % len(warn))
    else:
        print("结论：有 %d 项需要处理 ❌" % len(bad))
        for t in bad:
            print("   ❌ " + t.replace("**", ""))
    print("报表地址：%s" % vm.index_url(cfg))
    print("详细记录：%s" % LOG_PATH)
    print("=" * 72)

    log_line("结论：bad=%d warn=%d" % (len(bad), len(warn)))
    for lv, t in RESULTS:
        log_line("   %s %s" % (lv, t.replace("**", "")))

    if args.notify:
        lines = ["### 🖥 展厅巡检 · 开机自检 %s" % dt.datetime.now().strftime("%m-%d %H:%M"),
                 ""]
        for lv, t in RESULTS:
            lines.append("- %s %s" % (lv, t.replace("**", "")))
        lines += ["", "报表：%s" % vm.index_url(cfg)]
        ok = dingtalk(cfg, "展厅巡检开机自检", lines)
        msg = "钉钉通知：%s" % ("已发送" if ok else "未发送（webhook 未配置或发送失败）")
        print(msg)
        log_line(msg)

    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
