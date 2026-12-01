#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
vnc_monitor.py — 展厅大屏定时截图巡检

做什么
------
用本机已安装的 RealVNC Viewer 连接指定大屏（例如「右侧6个屏-192.0.2.225」，
远端为 6×1920×1080 的横向大屏），每隔 5 分钟整屏截一次图，按屏切分后逐屏判断：

    空白页面 / 崩溃页面 / 没有页面（黑屏、无信号） / 登录用户名密码提示

命中异常就截图留档并通过钉钉群机器人告警。

运行方式
--------
    python vnc_monitor.py --once        跑一轮（计划任务用这个）
    python vnc_monitor.py --loop        常驻进程，内部定时 5 分钟一轮
    python vnc_monitor.py --test-alert  发一条测试告警，验证钉钉链路
    python vnc_monitor.py --selftest    用合成图自检检测逻辑
    python vnc_monitor.py --status      打印当前状态（冷却、基线等）
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import datetime as dt
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from ctypes import wintypes
from logging.handlers import RotatingFileHandler
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

import monitor_detect as detect
import monitor_alert as alerting
import monitor_ack as ack
import eventlog_monitor
import report as reporting
import screen_recover

# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
DATA_DIR = BASE_DIR / "data"
STATE_PATH = DATA_DIR / "state.json"
LOG_DIR = BASE_DIR / "logs"
TMP_DIR = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "vncmon" / "tmp"

DEFAULT_CONFIG = {
    "viewer_exe": r"C:\Program Files\RealVNC\VNC Viewer\vncviewer.exe",
    # 窗口摆放：tiny=缩小平铺在屏幕顶部（推荐）/ keep=不动 / minimize=最小化（会冻结画面，勿用）
    "viewer_window_mode": "tiny",
    "viewer_window_size": [236, 133],
    "targets": [],
    "schedule": {
        "days": [1, 2, 3, 4, 5, 6],
        "start": "09:00",
        "end": "20:00",
        "interval_minutes": 5,
        # 例外日期（YYYY-MM-DD，过期自动失效，不用手工恢复）：
        #   skip_dates  临时暂停日（当天不巡检、也不发日报）
        #   extra_dates 临时补巡日（即使不在 days 里也巡，时间窗仍然生效）
        "skip_dates": [],
        "extra_dates": [],
    },
    "detection": {
        "blank_std_threshold": 6.0,
        "blank_mean_dark_threshold": 25.0,
        "min_edge_density": 0.0035,
        "min_unique_colors": 120,
        "content_ratio_threshold": 0.35,
        # 近白空屏（白屏）：std 略高于 blank_std_threshold 但亮度很高、几乎没有
        # 边缘细节时也按白屏处理（崩溃页/白屏页常落在这一档，避免漏判成 low_content）
        "blank_white_std_threshold": 12.0,
        "blank_white_mean_threshold": 235.0,
        "baseline_samples": 20,
        "baseline_min_samples": 5,
        "run_ocr": True,
        "ocr_max_boxes": 100,
        "workers": 4,
        "stale_frames_limit": 4,
        # 画面变化告警：相对上一轮变化超过该比例即告警（40%）
        "change_ratio_threshold": 0.70,
        "change_alert": True,
        # 登录页判定收紧（2026-09-21，历史误报 139 次）：
        #   login_negative_check  —— 命中「退出登录/修改密码/切换登录方式」等已登录特征时不判登录页
        #   login_weak_need_sparse—— 弱判据（单独的"密码+登录"等）要求画面内容稀疏
        #   login_weak_edge_max   —— 上面这个"稀疏"的边缘密度上限
        "login_negative_check": True,
        "login_weak_need_sparse": True,
        "login_weak_edge_max": 0.03,
    },
    # 白屏 / 崩溃自动刷新：先发刷新键救一次，刷新后仍异常才告警
    "auto_refresh": {
        "enabled": True,
        "kinds": ["blank", "crash", "no_page"],
        "max_attempts": 2,
        "wait_seconds": 12,
        "keys": [["f5"], ["ctrl", "r"]],
        "max_total_seconds": 180,
        "notify_recovered": False,
        # 登录页自愈：先把光标移到画面正中点一下左键，恢复则不告警
        "click_kinds": ["login"],
        "click_attempts": 2,
        "click_wait_seconds": 12,
    },
    # 巡检收尾的鼠标停放：放到画面正中（或从右侧中央「划走」回正中），
    # 避免光标停在远端页面的悬停热区上、也避免截图里留着鼠标。
    "cursor": {
        "park_after_inspect": True,
        "mode": "center",            # center = 直接放画面正中；sweep = 从右侧中央划走回正中
        "to_ratio": [0.5, 0.5],
        "from_ratio": [0.94, 0.5],
        "steps": 8,
        "settle": 0.1,
    },
    "alert": {
        "cooldown_minutes": 60,
        "notify_recovery": True,
        "at_all": False,
        "at_mobiles": [],
        "webhook_url": "",
        "sign_secret": "",
        "max_images_per_alert": 3,
        "embed_image": False,
        # 告警消息上的「确认无异常」按钮：人工确认后静默 N 小时（报表仍记录）；
        # ack_secret 用于给按钮链接签名，防止被随意构造
        "ack_silence_hours": 24,
        "ack_secret": "",
        "daily_report": {
            "enabled": True,
            "time": "09:30"
        },
        "app": {
            "client_id": "",
            "client_secret": "",
        },
    },
    "report": {
        "enabled": True,
        "port": 8080,
        "bind": "203.0.113.0",
        "base_url": ""
    },
    "storage": {"shots_keep_days": 7},
    # 大模型（钉钉 @问答机器人用，见 llm_client.py / dingtalk_bot.py）
    "llm": {
        "base_url": "https://tokenhub.tencentmaas.com/v1",
        "api_key": "",
        "model": "deepseek-v3.2",
        "timeout": 60,
        "max_tokens": 1200,
        "temperature": 0.5,
    },
    "bot": {
        "enabled": True,
    },
}

log = logging.getLogger("vncmon")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def setup_logging(verbose: bool = False) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    fh = RotatingFileHandler(LOG_DIR / "vnc_monitor.log", maxBytes=5 * 1024 * 1024,
                             backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)


def load_config(path: Path = CONFIG_PATH) -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
        log.warning("未找到配置文件，已生成默认配置：%s", path)
        return json.loads(json.dumps(DEFAULT_CONFIG))
    cfg = json.loads(path.read_text(encoding="utf-8"))
    # 与默认值合并，保证新增字段有兜底
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    for k, v in cfg.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k].update(v)
        else:
            merged[k] = v
    return merged


def save_config(cfg: dict, path: Path = CONFIG_PATH) -> None:
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def load_state() -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            log.warning("状态文件损坏，重建：%s", STATE_PATH)
    return {"cooldowns": {}, "baselines": {}, "last_status": {}, "active_alerts": {}}


def save_state(state: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def _calendar_day(cfg: dict, now: dt.datetime) -> tuple:
    """按日历判断今天是否巡检日 -> (是否, 原因)。

    规则（2026-09-21 起）：**法定节假日一律不监控/不告警/不自动恢复**；
    仅工作日（周一~周五）巡检；普通周六与法定节假日不巡检（调休补班周六
    视为工作日，仍巡）。
    优先级：config.holidays / extra_workdays 手工覆盖 > chinese-calendar 日历库
    > schedule.days 兜底（日历库不可用时退回旧的周一~周五）。
    """
    sched = cfg.get("schedule", {})
    today = now.strftime("%Y-%m-%d")
    if today in {str(d) for d in (sched.get("holidays") or [])}:
        return False, "今天在 schedule.holidays 里（配置节假日）"
    if today in {str(d) for d in (sched.get("extra_workdays") or [])}:
        return True, "今天在 schedule.extra_workdays 里（配置补班日）"
    if not sched.get("follow_calendar", True):
        days = sched.get("days", [1, 2, 3, 4, 5, 6])
        return now.isoweekday() in days, f"按 schedule.days={days} 判断"
    try:
        import chinese_calendar as cc
    except Exception:
        days = sched.get("days", [1, 2, 3, 4, 5, 6])
        return (now.isoweekday() in days,
                f"未安装 chinese-calendar，按 schedule.days={days} 判断")
    try:
        # 注意：库里 is_holiday=True 只代表「休息日」——普通周末也是 True 且
        # 没有名称；**法定节假日一定带名称**（如 National Day）。用名称区分。
        is_hol, hol_name = cc.get_holiday_detail(now.date())
        hol_name = str(hol_name or "")
        if is_hol and hol_name:
            return False, f"今天是法定节假日（{hol_name}），不监控/不告警/不自动恢复"
        if cc.is_workday(now.date()):
            return True, "今天是工作日（日历，含调休补班）"
    except NotImplementedError:
        days = sched.get("days", [1, 2, 3, 4, 5, 6])
        return (now.isoweekday() in days,
                f"日历库暂无 {today} 数据，按 schedule.days={days} 判断")
    if now.isoweekday() == 6:
        return False, "今天是周六，按新策略（仅工作日周一~周五）不巡检"
    days = sched.get("days", [1, 2, 3, 4, 5, 6])
    return now.isoweekday() in days, f"今天周日且非补班日，按 schedule.days={days} 判断"


def alert_window_decision(cfg: dict, now: dt.datetime | None = None) -> tuple:
    """告警时间窗（默认 09:30-20:00）-> (是否可发告警, 原因)。

    监控/自动恢复从 08:30 开始，但 09:30 前发现的异常只写报表 + 自动恢复，
    不发钉钉、不占冷却名额 —— 若持续到 09:30 后由下一轮正常告警。
    """
    now = now or dt.datetime.now()
    sched = cfg.get("schedule", {})
    s = str(sched.get("alert_start", "09:30"))
    e = str(sched.get("end", "20:00"))

    def _t(x):
        hh, mm = str(x).split(":")
        return dt.time(int(hh), int(mm))

    if _t(s) <= now.time() <= _t(e):
        return True, f"告警时间窗 {s}-{e}"
    return False, (f"当前 {now.strftime('%H:%M')} 不在告警时间窗 {s}-{e} 内"
                   "（只监控+自动恢复+写报表，不发告警）")


def window_decision(cfg: dict, now: dt.datetime | None = None) -> tuple:
    """判断此刻是否该巡检，返回 (是否可以跑, 原因说明)。

    schedule 支持三种例外（都是 YYYY-MM-DD 列表，过期自动失效，无需手工恢复）：
      * skip_dates  —— 临时暂停日（如今天休息），优先级最高
      * extra_dates —— 临时补巡日（如周末临时开馆，即便不在 days 里也巡）
      * days        —— 兜底排期（1=周一 … 7=周日；日历库不可用时使用）
    时间窗 start~end 对所有情况都生效（补巡日也只在该时段内跑）。
    2026-09-21 起：默认按日历判断工作日（法定节假日不巡检，普通周六不巡检；
    调休补班的周六/日照常），可用 schedule.follow_calendar=false 关闭。
    """
    now = now or dt.datetime.now()
    sched = cfg.get("schedule", {})
    today = now.strftime("%Y-%m-%d")

    def _t(s):
        hh, mm = str(s).split(":")
        return dt.time(int(hh), int(mm))

    start = sched.get("start", "08:30")
    end = sched.get("end", "20:00")
    skip = {str(d) for d in (sched.get("skip_dates") or [])}
    extra = {str(d) for d in (sched.get("extra_dates") or [])}

    if today in skip:
        return False, f"{today} 在 schedule.skip_dates 里（临时暂停巡检）"
    if today in extra:
        if not (_t(start) <= now.time() <= _t(end)):
            return False, (f"补巡日但当前 {now.strftime('%H:%M')} "
                           f"不在巡检时段 {start}-{end} 内")
        return True, "补巡日，可巡检"
    ok, why = _calendar_day(cfg, now)
    if not ok:
        return False, why
    if not (_t(start) <= now.time() <= _t(end)):
        return False, f"当前 {now.strftime('%H:%M')} 不在巡检时段 {start}-{end} 内"
    return True, why + "，可巡检"


def within_window(cfg: dict, now: dt.datetime | None = None) -> bool:
    return window_decision(cfg, now)[0]


# ---------------------------------------------------------------------------
# Windows 窗口 / 进程操作（纯 ctypes，不依赖 pywin32）
# ---------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


# ---------------------------------------------------------------------------
# 单实例锁：避免两个巡检进程同时跑
# 典型场景：09:30 的日报任务和 09:30 那一轮 5 分钟巡检撞在一起，
# 两个进程会同时连 VNC、抢 CPU、互相覆盖临时截图，所以必须互斥。
# ---------------------------------------------------------------------------
LOCK_PATH = DATA_DIR / "cycle.lock"
LOCK_STALE_SECONDS = 900  # 超过 15 分钟视为残留锁


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    try:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    except Exception:
        return False


def acquire_cycle_lock(wait_seconds: float = 0.0, poll: float = 3.0) -> bool:
    """拿巡检锁：拿到 True；等满 wait_seconds 还没拿到返回 False。"""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        return True
    deadline = time.time() + max(0.0, wait_seconds)
    while True:
        holder_pid, holder_ts = 0, 0.0
        try:
            if LOCK_PATH.exists():
                parts = LOCK_PATH.read_text(encoding="utf-8").split()
                holder_pid = int(parts[0]) if parts else 0
                holder_ts = float(parts[1]) if len(parts) > 1 else 0.0
        except Exception:
            holder_pid, holder_ts = 0, 0.0

        busy = bool(holder_pid) and _pid_alive(holder_pid) and \
            (time.time() - holder_ts) < LOCK_STALE_SECONDS
        if not busy:
            try:
                LOCK_PATH.write_text(f"{os.getpid()} {time.time()}", encoding="utf-8")
                return True
            except Exception:
                return True  # 锁机制不可用时不阻塞巡检
        if time.time() >= deadline:
            return False
        time.sleep(poll)


def release_cycle_lock() -> None:
    try:
        if LOCK_PATH.exists():
            parts = LOCK_PATH.read_text(encoding="utf-8").split()
            if parts and int(parts[0]) == os.getpid():
                LOCK_PATH.unlink()
    except Exception:
        pass


def touch_cycle_lock() -> None:
    """巡检进行中刷新锁时间戳（心跳）。

    慢周期一轮可能远超 15 分钟（VNC 逐台重连时 24 个目标能跑半小时），
    不刷新的话下一个调度实例会把锁当「残留锁」抢走 → 两轮检测并发，
    造成重复告警 / state 互相覆盖（2026-09-21 上午实际发生过）。
    """
    try:
        if LOCK_PATH.exists():
            parts = LOCK_PATH.read_text(encoding="utf-8").split()
            if parts and int(parts[0]) == os.getpid():
                LOCK_PATH.write_text(f"{os.getpid()} {time.time()}", encoding="utf-8")
    except Exception:
        pass


def lock_holder() -> int:
    try:
        if LOCK_PATH.exists():
            parts = LOCK_PATH.read_text(encoding="utf-8").split()
            pid = int(parts[0]) if parts else 0
            return pid if _pid_alive(pid) else 0
    except Exception:
        pass
    return 0


def _window_text(hwnd) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def find_windows(title_substr: str) -> list[tuple[int, int, str]]:
    """按标题子串查找可见顶层窗口，返回 [(hwnd, pid, title)]。"""
    found = []

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        title = _window_text(hwnd)
        if title and title_substr in title:
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            found.append((int(hwnd), int(pid.value), title))
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return found


# IP 边界匹配：避免 host="192.0.2.9" 误命中 "...151.96" 的窗口（串屏根因）
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def _match_key_in_title(title: str, key: str) -> bool:
    """判断 key 是否匹配窗口标题。

    - key 是 IPv4 时：要求 IP 后面紧跟的下一字符不是数字或点，
      即 ``192.0.2.9`` 不会命中 ``192.0.2.96``；
      同时 IP 前面也不能是数字或点（防止 ``203.0.113.151.9`` 这类）。
    - 其它 key（名称 / window_hints）：按普通大小写不敏感子串匹配。
    """
    if not key or not title:
        return False
    if _IPV4_RE.match(key.strip()):
        # (?<![.\d]) 前置边界，(?![.\d]) 后置边界
        pat = r"(?<![.\d])" + re.escape(key.strip()) + r"(?![.\d])"
        return re.search(pat, title) is not None
    return key.lower() in title.lower()


def find_windows_by_key(key: str) -> list[tuple[int, int, str]]:
    """按 key 查窗口：IP 用边界匹配，名称/提示词用子串匹配。"""
    found = []

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        title = _window_text(hwnd)
        if title and _match_key_in_title(title, key):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            found.append((int(hwnd), int(pid.value), title))
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return found


# ---- RealVNC「设备身份校验」对话框自动确认 ---------------------------------
WM_COMMAND = 0x0111
BN_CLICKED = 0
CONTINUE_BTN_ID = 257  # 实测 Identity Check 对话框里 Continue 按钮的控件 ID


def _find_identity_check_dialogs() -> list[int]:
    """找桌面上所有 RealVNC「Identity Check」对话框，返回 hwnd 列表。"""
    return [h for h, _pid, _t in find_windows("Identity Check")]


def click_continue_button(dlg_hwnd: int) -> bool:
    """向身份校验对话框发送「点击 Continue」。

    对话框是 RealVNC 自绘 UI（os::Window::Dialog），Continue 按钮是控件 ID=257
    的标准 Button。实测 PostMessage(WM_COMMAND, MAKEWPARAM(0, 257), btn_hwnd)
    能可靠触发「继续连接」。
    """
    button = None

    def _cb(child, _lparam):
        nonlocal button
        if user32.GetDlgCtrlID(child) == CONTINUE_BTN_ID:
            n = user32.GetWindowTextLengthW(child)
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(child, buf, n + 1)
            if "Continue" in buf.value:
                button = int(child)
        return True

    try:
        user32.EnumChildWindows(dlg_hwnd, WNDENUMPROC(_cb), 0)
    except Exception:
        return False
    if button is None:
        return False
    try:
        wparam = (BN_CLICKED << 16) | CONTINUE_BTN_ID
        user32.PostMessageW(dlg_hwnd, WM_COMMAND, wparam, button)
        return True
    except Exception:
        return False


def auto_confirm_identity_checks(max_wait: float = 8.0, poll: float = 1.0) -> int:
    """等待并自动点掉 RealVNC 身份校验对话框，返回处理的数量。

    背景：部分展厅机器（如 192.0.2.14/20/61）每次连接都弹
    「Device identity check failed」—— 不点 Continue 会话建立不起来，
    表现为「连接成功但截图拿不到画面」。对话框未被确认时约 30s 超时自动断开，
    所以这里启动 Viewer 后主动轮询、出现即点。
    """
    n = 0
    deadline = time.time() + max_wait
    while time.time() < deadline:
        dlgs = _find_identity_check_dialogs()
        if not dlgs:
            if n:
                break  # 已处理过、对话框消失即成功
            time.sleep(poll)
            continue
        for d in dlgs:
            if click_continue_button(d):
                log.info("已自动确认 RealVNC 身份校验对话框（Continue）")
                n += 1
        time.sleep(poll)
    return n


def find_window(title_substr: str) -> tuple[int, str] | None:
    """按标题子串查找可见顶层窗口，返回 (pid, title)。"""
    hits = find_windows(title_substr)
    return (hits[0][1], hits[0][2]) if hits else None


# ---- RealVNC 连接错误弹窗自动关闭 + 端口预检 -------------------------------
VNC_SURFACE_CLASS = "vwr::CSurfaceWin"


def _window_class(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    try:
        user32.GetClassNameW(hwnd, buf, 256)
        return buf.value
    except Exception:
        return ""


def _find_vnc_error_dialogs() -> list[int]:
    """找 RealVNC 的错误弹窗（连接超时 / 认证失败 / 连接被拒）。

    正常会话窗口：标题 '<目标名> - RealVNC Viewer'、类名 vwr::CSurfaceWin。
    错误弹窗：标题就是 'RealVNC Viewer'（或含 Timed out / Error），类名是
    os::Window::Dialog 之类。Identity Check 标题为 'Identity Check'，不会命中。
    """
    out = []
    for hwnd, _pid, title in find_windows("RealVNC Viewer"):
        if _window_class(hwnd) == VNC_SURFACE_CLASS:
            continue
        t = title.strip()
        if t == "RealVNC Viewer" or "Timed out" in t or "Error" in t or "错误" in t:
            out.append(hwnd)
    return out


def dismiss_vnc_error_dialogs() -> int:
    """自动点掉 / 关掉 RealVNC 错误弹窗，返回处理数量。

    错误弹窗标题不含目标名或 IP，close_target_viewers 按目标找窗口永远找不到，
    会一直堆在桌面挡住后续抓图，所以必须单独清理。
    """
    n = 0
    for dlg in _find_vnc_error_dialogs():
        def _cb(child, _lparam):
            buf = ctypes.create_unicode_buffer(128)
            try:
                user32.GetWindowTextW(child, buf, 128)
                text = buf.value.strip().lstrip("&").upper()
                if text in ("OK", "确定"):
                    cid = int(user32.GetDlgCtrlID(child)) & 0xFFFF
                    wparam = (0 << 16) | cid          # BN_CLICKED
                    user32.PostMessageW(dlg, 0x0111, wparam, child)  # WM_COMMAND
            except Exception:
                pass
            return True

        try:
            user32.EnumChildWindows(dlg, WNDENUMPROC(_cb), 0)
        except Exception:
            pass
        try:
            user32.PostMessageW(dlg, 0x0010, 0, 0)   # WM_CLOSE 兜底
        except Exception:
            pass
        n += 1
    if n:
        log.info("已自动关闭 %d 个 RealVNC 错误弹窗（连接超时等）", n)
    return n


def vnc_port_reachable(target: dict, timeout: float = 1.5) -> tuple[bool, str]:
    """启动 Viewer 前探 VNC 服务端口，避免对离线机器白等并弹超时框。

    .vnc 里 Host 可能是 '203.0.113.4' 或 '203.0.113.4::5900'；Port= 行优先。
    18 台目标用 ConnMethod=udp，但 RealVNC Server 仍监听 TCP 5900
    （2026-11-11 实测 24 台里 23 台通，仅离线的 ls16 不通），不会误杀。
    """
    host = str(target.get("host") or "").strip()
    port = 5900
    conf = target.get("vnc_config") or ""
    try:
        for line in Path(conf).read_text(encoding="utf-8", errors="ignore").splitlines():
            k, _, v = line.partition("=")
            k, v = k.strip().lower(), v.strip()
            if k == "port" and v.isdigit():
                port = int(v)
            elif k == "host" and not host:
                host = v
    except Exception:
        pass
    if "::" in host:
        h, _, p = host.rpartition("::")
        if p.isdigit():
            host, port = h, int(p)
    detail = f"{host}:{port}"
    if not host:
        return True, "未配置 host，跳过预检"
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True, detail
    except Exception:
        return False, detail
    finally:
        s.close()


def find_target_windows(target: dict) -> list[tuple[int, int, str]]:
    """查找该目标对应的所有 VNC Viewer 窗口。

    注意：RealVNC 可能处于「多窗口模式」，此时每块屏是一个标题带
    `- Monitor N` 的独立窗口，只能截到单块屏；需要优先使用不带
    Monitor 标记的整墙窗口。

    匹配顺序：**host（IP）优先**——不同机器的浏览器标签可能显示相似的
    页面路径（曾出现 151.14 的窗口标题恰好包含另一目标「后端-屏幕3」的
    完整名称），IP 在标题里是唯一的，name 匹配只作回退。

    ⚠️ IP 必须用边界匹配（find_windows_by_key）：曾出现 host=192.0.2.9
    （屏幕14）用普通子串匹配误命中 192.0.2.96（屏幕11）的窗口，导致
    屏幕14 长期抓到屏幕11 的画面。IP 后必须跟非数字/非点字符才算命中。

    window_hints：额外匹配关键词（config 里按目标配置）。适用于窗口标题
    既不含 IP、页面名又与 .vnc 文件名不一致的目标（如 151.23——它的窗口
    标题是远端浏览器页面名，只有「左侧屏幕15」这个前缀是稳定的）。
    """
    keys = [target.get("host", "")]
    keys.extend(target.get("window_hints") or [])
    keys.append(target.get("name", ""))
    for key in keys:
        if not key:
            continue
        hits = find_windows_by_key(key)
        if hits:
            # 优先选整墙窗口（标题里没有 "Monitor N"）
            hits.sort(key=lambda x: ("Monitor " in x[2], x[1]))
            return hits
    return []


def find_target_viewer(target: dict) -> tuple[int, str] | None:
    """查找该目标对应的 VNC Viewer 窗口（优先整墙窗口）。"""
    hits = find_target_windows(target)
    return (hits[0][1], hits[0][2]) if hits else None


def minimize_target_windows(target: dict) -> int:
    """⚠️ 不要用：把 VNC 窗口最小化。

    实测（tools/test_stale_frame.py）最小化后 RealVNC 会**停止推送画面更新**，
    `-screenshot` 只能拿到冻结的旧帧 —— 曾导致连续 59 轮画面一模一样，
    监控等于失效。仅保留给排障用。
    """
    SW_MINIMIZE = 6
    n = 0
    for hwnd, _pid, _title in find_target_windows(target):
        try:
            user32.ShowWindow(hwnd, SW_MINIMIZE)
            n += 1
        except Exception:
            pass
    return n


def tidy_target_windows(target: dict, cfg: dict) -> int:
    """把 VNC 窗口缩小并沿屏幕顶部排成一排。

    **不能用最小化**（会导致画面冻结，见 minimize_target_windows 的说明）。
    改成「缩小 + 平铺」：窗口保持可见，画面持续刷新，桌面也不会被 7 个满屏窗口铺满。
    """
    mode = str(cfg.get("viewer_window_mode", "tiny")).lower()
    hits = find_target_windows(target)
    if not hits or mode == "keep":
        return 0
    if mode == "minimize":
        return minimize_target_windows(target)

    try:
        size = cfg.get("viewer_window_size", [236, 133])
        w, h = int(size[0]), int(size[1])
    except Exception:
        w, h = 236, 133
    step = w + 8
    SW_RESTORE = 9
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    n = 0
    for i, (hwnd, _pid, _title) in enumerate(hits):
        try:
            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetWindowPos(hwnd, 0, i * step, 0, w, h,
                                SWP_NOZORDER | SWP_NOACTIVATE)
            n += 1
        except Exception:
            pass
    return n


def restore_if_minimized(target: dict) -> int:
    """把被最小化的窗口还原回来。

    最小化会冻结画面（同上），所以每轮截图前都兜一下，
    防止有人手动最小化后监控悄悄失效。
    """
    SW_RESTORE = 9
    n = 0
    for hwnd, _pid, _title in find_target_windows(target):
        try:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
                n += 1
        except Exception:
            pass
    return n


def close_target_viewers(target: dict) -> int:
    """关闭该目标的所有 VNC 窗口，返回关闭数量。"""
    # 连接超时等错误弹窗标题只有「RealVNC Viewer」，不含目标名 / IP，
    # 按目标找窗口永远找不到；这里统一清掉，避免弹窗堆在桌面挡住抓图。
    dismiss_vnc_error_dialogs()
    hits = find_target_windows(target)
    if not hits:
        return 0
    WM_CLOSE = 0x0010
    for hwnd, _pid, _title in hits:
        try:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        except Exception:
            pass
    time.sleep(2)

    # 仍有残留窗口就结束其进程
    for hwnd, pid, title in hits:
        if find_windows(title):
            try:
                PROCESS_TERMINATE = 0x0001
                handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
                if handle:
                    kernel32.TerminateProcess(handle, 0)
                    kernel32.CloseHandle(handle)
            except Exception:
                pass
    time.sleep(2)
    return len(hits)


def launch_viewer(exe: str, config_file: str) -> None:
    """以脱离方式启动 VNC Viewer（不会随本进程退出而被回收）。"""
    subprocess.Popen(
        [exe, "-config", config_file],
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def ensure_viewer(target: dict, cfg: dict, wait_seconds: int = 30) -> int:
    """确保目标大屏的 VNC Viewer 已连接，返回其 PID。"""
    exe = cfg["viewer_exe"]
    if not Path(exe).exists():
        raise RuntimeError(f"未找到 VNC Viewer：{exe}")

    # 目标整机离线时不要启动 Viewer：RealVNC 会弹「Timed out waiting for a
    # response from the computer」模态框；而 Viewer 主窗口在会话建立前就已存在，
    # 旧逻辑会误判「已连接」，接着 -screenshot 空等 40s × 3 轮（约 3 分钟/轮）。
    reachable, detail = vnc_port_reachable(target)
    if not reachable:
        dismiss_vnc_error_dialogs()
        close_target_viewers(target)
        raise RuntimeError(f"目标 VNC 端口不可达（{detail}），跳过本轮，不启动 Viewer")

    hit = find_target_viewer(target)
    if hit:
        log.info("复用已连接的 VNC Viewer（PID %s）", hit[0])
        return hit[0]

    conf = target.get("vnc_config", "")
    if not Path(conf).exists():
        raise RuntimeError(f"未找到 VNC 连接文件：{conf}")

    log.info("启动 VNC Viewer：%s", conf)
    launch_viewer(exe, conf)

    # 部分机器每次连接都弹「设备身份校验」对话框，不点 Continue 建立不了会话：
    # 启动后立即轮询处理（对话框约 30s 超时自动断开，必须赶在那之前点掉）
    auto_confirm_identity_checks(max_wait=6.0)

    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        time.sleep(2)
        # 连接等待期间也要兜底：对话框可能在首帧渲染前后才弹出来
        auto_confirm_identity_checks(max_wait=1.0)
        if dismiss_vnc_error_dialogs():
            # 对端无响应 / 认证失败等错误框：立即关掉并快速失败，不再空等 30s
            close_target_viewers(target)
            raise RuntimeError(f"RealVNC 连接报错（错误弹窗已自动关闭）：{target.get('host')}")
        hit = find_target_viewer(target)
        if hit:
            log.info("VNC 已连接（PID %s）：%s", hit[0], hit[1])
            time.sleep(3)  # 等首帧渲染完成
            tidy_target_windows(target, cfg)
            return hit[0]
    raise RuntimeError(f"{wait_seconds}s 内未建立到 {target.get('host')} 的 VNC 连接")


def request_screenshot(exe: str, pid: int, out_path: Path, timeout: int = 90) -> bool:
    """调用 vncviewer -screenshot，等待图片落盘。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        try:
            out_path.unlink()
        except OSError:
            pass
    try:
        subprocess.run(
            [exe, "-screenshot", str(pid), str(out_path)],
            timeout=timeout,
            capture_output=True,
            creationflags=CREATE_NEW_PROCESS_GROUP,
        )
    except Exception as exc:
        log.debug("screenshot 命令异常：%s", exc)
        return False

    deadline = time.time() + 40
    while time.time() < deadline:
        if out_path.exists() and out_path.stat().st_size > 1024:
            time.sleep(0.4)  # 等写盘结束
            return True
        time.sleep(0.5)
    return False


def expected_width_of(target: dict) -> int | None:
    """该目标期望的整幅画面宽度；返回 None 表示不做分辨率校验。

    只有「一块 VNC 画面里拼了多块屏」的目标才需要校验——RealVNC 一旦进入
    单屏 / 多窗口模式，就只会返回其中一块屏，宽度会明显偏小。
    """
    if target.get("expected_width"):
        return int(target["expected_width"])
    total = int(target.get("screens", 1))
    sw = int(target.get("screen_width", 0))
    if total > 1 and sw > 0:
        return total * sw
    return None


def capture_once(target: dict, cfg: dict, attempts: int = 3) -> Image.Image:
    """完成一次「确保连接 -> 截图 -> 校验分辨率」，返回整幅画面。

    RealVNC 可能因为「多窗口 / 单屏」模式只截到一块屏（标题会带 `- Monitor N`），
    这时会自动关掉窗口重开，直到拿到完整画面。
    """
    exe = cfg["viewer_exe"]
    expected_w = expected_width_of(target)
    name = target.get("name", target.get("host", ""))
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    # 带 PID：万一同机有两个巡检进程（例如 09:30 日报与 5 分钟巡检撞上），
    # 也不会互相覆盖同一个临时截图文件
    out = TMP_DIR / f"shot_{os.getpid()}.png"

    last_err = "未知错误"
    for attempt in range(1, attempts + 1):
        try:
            pid = ensure_viewer(target, cfg)
        except Exception as exc:
            last_err = f"VNC 连接不可用：{exc}"
            close_target_viewers(target)
            # 端口不可达 / 连接报错是确定性失败，重试 3 次只会重复弹窗 + 白等
            if "端口不可达" in str(exc) or "RealVNC 连接报错" in str(exc):
                raise RuntimeError(last_err)
            time.sleep(2)
            continue

        # 关键：最小化的窗口会冻结画面，截图前先还原
        if restore_if_minimized(target):
            log.info("[%s] 检测到 VNC 窗口被最小化，已还原（最小化会冻结画面）", name)
            time.sleep(2)

        img = None
        if not request_screenshot(exe, pid, out):
            last_err = "调用 vncviewer -screenshot 后未得到截图文件"
        else:
            try:
                img = Image.open(out)
                img.load()
                img = img.convert("RGB")
            except Exception as exc:
                last_err = f"截图文件无法打开：{exc}"
                img = None

        if img is not None:
            if expected_w is None or img.width >= expected_w * 0.95:
                if attempt > 1:
                    log.info("[%s] 重建 VNC 窗口后已恢复正常画面 %s", name, img.size)
                return img
            last_err = (
                f"截图分辨率 {img.width}x{img.height} 与预期宽度 {expected_w} 不符，"
                f"VNC 窗口疑似处于「单屏 / 多窗口」模式"
            )

        log.warning("[%s] %s，正在重建 VNC 窗口后重试（第 %d/%d 次）",
                    name, last_err, attempt, attempts)
        close_target_viewers(target)

    raise RuntimeError(f"多次重试后仍无法获取完整画面：{last_err}")


def _legacy_capture_once(target: dict, cfg: dict) -> Image.Image:
    """（保留的旧实现）不做分辨率校验的简单采集。"""
    exe = cfg["viewer_exe"]
    pid = ensure_viewer(target, cfg)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    out = TMP_DIR / "shot.png"
    ok = request_screenshot(exe, pid, out)
    if not ok:
        try:
            pid = ensure_viewer(target, cfg)
        except Exception as exc:
            raise RuntimeError(f"VNC 连接不可用：{exc}")
        ok = request_screenshot(exe, pid, out)
    if not ok:
        raise RuntimeError("调用 vncviewer -screenshot 后未得到截图文件")
    img = Image.open(out)
    img.load()
    return img.convert("RGB")


# ---------------------------------------------------------------------------
# 文件留档 / 网页报表
# ---------------------------------------------------------------------------
def target_slug(target) -> str:
    """目标的 URL 安全短名（优先用配置里的 slug）。"""
    if isinstance(target, dict):
        slug = (target.get("slug") or "").strip()
        if slug:
            return slug
        name = target.get("name") or target.get("host") or "target"
    else:
        name = str(target)
    out = "".join(c if (c.isascii() and (c.isalnum() or c in "-_.")) else "_" for c in name)
    return out.strip("_") or "target"


def archive_dir(target, now: dt.datetime) -> Path:
    """本次巡检的留档目录：shots/日期/短名_时分秒"""
    slug = target_slug(target)
    d = BASE_DIR / "shots" / now.strftime("%Y-%m-%d") / f"{slug}_{now.strftime('%H%M%S')}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def rel_dir(shots_dir: Path) -> str:
    """相对 shots 根目录的路径，用于拼 URL / 相对链接。"""
    try:
        return Path(shots_dir).relative_to(BASE_DIR / "shots").as_posix()
    except Exception:
        return Path(shots_dir).as_posix()


def local_ip() -> str:
    """取本机内网 IP，优先 192.0.2.x.x（和监控目标同网段）。"""
    best = ""
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip or ip.startswith("127."):
                continue
            if ip.startswith("192.0.2."):
                return ip
            best = best or ip
    except Exception:
        pass
    if best:
        return best
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("203.0.113.5", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "203.0.113.1"


def report_base_url(cfg: dict) -> str:
    rcfg = cfg.get("report", {})
    url = (rcfg.get("base_url") or "").strip()
    if url:
        return url.rstrip("/")
    return f"http://{local_ip()}:{int(rcfg.get('port', 8080))}"


def report_url(cfg: dict, shots_dir: Path) -> str:
    rel = rel_dir(shots_dir)
    if rel.startswith("shots/"):
        # 报表服务的根目录就是 shots/，URL 里不能再带一层 shots/
        # （此前钉钉里的「查看巡检详情」链接一直是 404）
        rel = rel[len("shots/"):]
    return f"{report_base_url(cfg)}/{rel}/report.html"


def index_url(cfg: dict) -> str:
    return f"{report_base_url(cfg)}/index.html"


def platform_alert_url(cfg: dict) -> str:
    """统一监控平台的告警中心（告警也可在平台侧查看 / 人工确认）。"""
    base = str((cfg.get("alert") or {}).get("platform_url")
               or "http://192.0.2.200:8080").rstrip("/")
    return base + "/alerts"


def _port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True
    except Exception:
        return False
    finally:
        s.close()


def ensure_report_server(cfg: dict) -> bool:
    """确保报表网页服务在跑（没跑就用脱离进程拉起来）。"""
    rcfg = cfg.get("report", {})
    if not rcfg.get("enabled", True):
        return False
    port = int(rcfg.get("port", 8080))
    if _port_open("203.0.113.1", port):
        return True
    script = BASE_DIR / "report_server.py"
    if not script.exists():
        log.warning("未找到报表服务脚本：%s", script)
        return False
    try:
        subprocess.Popen(
            [sys.executable, str(script), "--port", str(port)],
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        log.warning("报表服务启动失败：%s", exc)
        return False
    for _ in range(20):
        time.sleep(0.5)
        if _port_open("203.0.113.1", port):
            log.info("报表服务已启动：%s", report_base_url(cfg))
            return True
    log.warning("报表服务启动后端口 %d 仍未监听", port)
    return False


def prune_shots(keep_days: int) -> int:
    """删除 shots/ 下超期日期目录，返回删除的目录数。

    保留最近 keep_days 个自然日（含当天）。只匹配 YYYY-MM-DD 命名的
    子目录，其余（index.html、_test_scroll 等）不动。
    """
    root = BASE_DIR / "shots"
    if not root.exists() or keep_days <= 0:
        return 0
    cutoff = dt.date.today() - dt.timedelta(days=keep_days - 1)
    removed = 0
    for child in root.iterdir():
        if not child.is_dir():
            continue
        try:
            d = dt.datetime.strptime(child.name, "%Y-%m-%d").date()
        except ValueError:
            continue
        if d < cutoff:
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
            log.info("清理过期截图目录：%s", child.name)
    return removed


# ---------------------------------------------------------------------------
# 一轮巡检
#
# 拆成两个阶段，兼顾「稳定」和「快」：
#   阶段1 采集：逐个目标连 VNC + 截图 + 切屏（串行，避免多个 VNC 窗口互相干扰）
#   阶段2 分析：把所有目标的屏幕汇总到一个线程池里并发跑 OCR
#             （实测 4 并发有 4 倍加速，12 块屏从 ~120s 降到 ~35s）
# ---------------------------------------------------------------------------
def _baseline_of(samples: list, baseline_min: int):
    if len(samples) >= baseline_min:
        s = sorted(samples)
        return s[len(s) // 2]
    return None


def _merged_detect_cfg(detect_cfg: dict, target: dict) -> dict:
    """全局 detection 配置 + 目标级 detection 覆盖（浅合并）。

    用于「只有个别目标需要某项检测」的场景，比如 rs10 的全屏检测：
    targets 里配 "detection": {"fullscreen_check": true} 即只对该目标生效。
    """
    tcfg = target.get("detection")
    if not tcfg:
        return detect_cfg
    merged = dict(detect_cfg)
    merged.update(tcfg)
    return merged


def _analyze_worker(task):
    """线程池任务：分析单块屏。prev_gray 为 None 时不做变化对比。"""
    ctx_index, idx, crop, baseline, detect_cfg, run_ocr, prev_gray = task
    # 4K 级别的超宽画面先降采样再分析：OCR / 像素统计内部本来就要降采样，
    # 判定结果不受影响，但 CPU 与内存开销降到 1/4
    # （实测 25 屏里有 2 块 4K 时全轮分析拖到 ~5 分钟）
    if crop.width > 2560:
        try:
            crop = crop.resize((1920, max(1, round(crop.height * 1920 / crop.width))),
                               Image.LANCZOS)
        except Exception:
            pass
    res = detect.analyze_screen(crop, idx, detect_cfg, baseline=baseline, run_ocr=run_ocr,
                                prev_gray=prev_gray)
    # 把原图挂到结果上，便于后续生成告警图
    setattr(res, "crop_image", crop)
    return res


def _default_refresh(target, keys, cfg):
    """默认的刷新动作：找到该目标的 VNC 窗口并发送刷新按键。"""
    return screen_recover.refresh_target(target, keys, cfg, finder=find_target_windows)


def _default_park(target, cfg):
    """默认的「收尾停放光标」动作：把光标放到画面正中。"""
    return screen_recover.park_target(target, cfg, finder=find_target_windows)


def _default_click(target, rx, ry):
    """默认的「点击画面」动作（登录页自愈用）。"""
    return screen_recover.click_target(target, None, finder=find_target_windows,
                                       rx=rx, ry=ry)


def park_target_cursor(target, cfg, park_fn=None) -> tuple:
    """巡检收尾：把光标停放到画面正中（配置 cursor.park_after_inspect=false 可关）。

    失败只记日志，不影响巡检结果。
    """
    ccfg = cfg.get("cursor") or {}
    if not ccfg.get("park_after_inspect", True):
        return False, "disabled"
    park_fn = park_fn or _default_park
    try:
        ok, method = park_fn(target, cfg)
        return bool(ok), str(method)
    except Exception as exc:  # noqa: BLE001
        log.warning("[%s] 停放光标异常（已忽略）：%s",
                    target.get("name", target.get("host", "?")), exc)
        return False, "exception"


def _screen_center_ratio(ctx, idx: int) -> tuple:
    """算出第 idx 块屏在整个远端画面里的中心点比例（用于点击该屏正中）。

    split_screens 横向均分（或按单屏分辨率切分），所以第 idx 块的中心约在
    ((idx-0.5)/count, 0.5)；能拿到实际宽度时按像素算更准。
    """
    count = max(1, len(ctx.get("screens") or []) or 1)
    full = ctx.get("full")
    sw = sh_ = None
    try:
        ss = str(ctx.get("screen_size") or "")
        if "x" in ss:
            sw, sh_ = (int(x) for x in ss.split("x", 1))
    except Exception:
        sw = sh_ = None
    if full is not None and sw and sw * count <= full.width + sw:
        x0 = (idx - 1) * sw
        return (min(1.0, (x0 + sw / 2.0) / float(full.width)), 0.5)
    return (min(1.0, (idx - 0.5) / float(count)), 0.5)


def recover_login_screens(
    contexts,
    analyzed,
    cfg,
    detect_cfg,
    run_ocr,
    baselines,
    baseline_min,
    now,
    click_fn=None,
    recapture_fn=None,
    sleep_fn=None,
) -> dict:
    """阶段 2.6：登录页自愈 —— 先移到画面正中点一下左键，恢复则不告警，
    **自愈失败（点击没送出 / 复检失败 / 仍是登录页）必须保留异常并告警**。

    只处理 auto_refresh.click_kinds（默认 ["login"]）里列出的异常类型。
      * 点击后复检正常 -> 结果按 OK 处理（不发告警），点击前画面留档为证据
      * 点击后仍异常   -> 保留原始异常类型（避免类型漂移），标记
                          auto_refresh.result="failed" / alert_required=True，
                          由阶段 3 的 apply_selfheal_failure() 强制送入告警链路，
                          并在钉钉消息里注明「已自动点击自愈 N 次仍未恢复」

    失败标记在每次尝试**开始前置为 failed**，成功复检再覆写为 recovered：
    这样即使点击没送出、复检截屏/切屏抛异常等中间路径提前 break/continue，
    也不会漏掉「已尝试自愈但失败」这个事实（否则该屏会被当成从未自愈过而静默）。

    返回 {目标名: [人类可读的处理摘要]}。
    """
    rcfg = cfg.get("auto_refresh") or {}
    if not rcfg.get("enabled", True):
        return {}
    kinds = set(rcfg.get("click_kinds") or [])
    if not kinds:
        return {}
    attempts_max = max(1, int(rcfg.get("click_attempts", 2)))
    wait_s = float(rcfg.get("click_wait_seconds", rcfg.get("wait_seconds", 12)))
    click_fn = click_fn or _default_click
    recapture_fn = recapture_fn or capture_once
    sleep_fn = sleep_fn or time.sleep

    stats: dict[str, list] = {}
    for ci, ctx in enumerate(contexts):
        if ctx.get("error"):
            continue
        target = ctx["target"]
        name = ctx["name"]
        pending = [
            idx for idx in range(1, len(ctx["screens"]) + 1)
            if analyzed.get((ci, idx)) is not None
            and getattr(analyzed[(ci, idx)], "anomaly", None) in kinds
        ]
        if not pending:
            continue

        ctx["auto_refresh"] = ctx.get("auto_refresh") or {}
        attempts_done = 0
        for attempt in range(1, attempts_max + 1):
            if not pending:
                break
            # 先给本轮所有待恢复屏预置「失败」：后续任何环节提前退出
            # （点击没送出 / 复检截屏失败 / 切屏失败）都保证有失败标记，
            # 阶段 3 才会把该屏强制送进告警链路。复检成功时再覆写为 recovered。
            for idx in pending:
                pre_kind = (getattr(analyzed.get((ci, idx)), "anomaly", None)
                            or detect.LOGIN)
                ctx["auto_refresh"].setdefault(idx, {}).update({
                    "kind": pre_kind, "action": "click", "attempts": attempt,
                    "method": "", "evidence": "", "result": "failed",
                    "alert_required": True,
                })
            # 逐屏点：多屏目标只点异常那块屏的中心
            clicked_any = False
            for idx in list(pending):
                rx, ry = _screen_center_ratio(ctx, idx)
                try:
                    ok, method = click_fn(target, rx, ry)
                except Exception as exc:  # noqa: BLE001
                    log.warning("[%s] 点击画面调用异常：%s", name, exc)
                    ok, method = False, "exception"
                if ok:
                    clicked_any = True
                else:
                    log.warning("[%s] 屏%d 点击画面未送出（%s）", name, idx, method)
            if not clicked_any:
                # 一次都没点出去：异常原样保留（阶段 3 会告警），补记失败原因
                for idx in pending:
                    ctx["auto_refresh"].setdefault(idx, {}).update({
                        "method": method, "reason": "click_not_sent"})
                break
            attempts_done = attempt
            log.info("[%s] 检测到 %d 块屏疑似登录页，第 %d/%d 次移动光标到画面正中并点击（等待 %ds 后复检）",
                     name, len(pending), attempt, attempts_max, int(wait_s))
            sleep_fn(wait_s)

            try:
                img = recapture_fn(target, cfg)
            except Exception as exc:
                log.warning("[%s] 点击后重新截屏失败：%s", name, exc)
                continue
            screen_count = len(ctx["screens"])
            screen_size = (int(target.get("screen_width", 1920)),
                           int(target.get("screen_height", 1080)))
            try:
                fresh = detect.split_screens(img, screen_count, screen_size)
            except Exception as exc:
                log.warning("[%s] 点击后切屏失败：%s", name, exc)
                continue

            ctx["full"] = img
            try:
                img.save(ctx["shots"] / "full.png")
            except Exception:
                pass

            for idx in list(pending):
                if idx - 1 >= len(fresh):
                    continue
                old_res = analyzed.get((ci, idx))
                old_crop = getattr(old_res, "crop_image", None)
                old_kind = getattr(old_res, "anomaly", "") or "anomaly"
                evidence = ""
                if old_crop is not None:
                    evidence = f"screen{idx}_{old_kind}_beforeclick.png"
                    try:
                        old_crop.save(ctx["shots"] / evidence)
                    except Exception:
                        evidence = ""

                crop = fresh[idx - 1]
                key = f"{name}#{idx}"
                baseline = _baseline_of(baselines.get(key, []), baseline_min)
                res = detect.analyze_screen(crop, idx, _merged_detect_cfg(detect_cfg, target),
                                            baseline=baseline, run_ocr=run_ocr,
                                            prev_gray=None)
                # 自愈后异常类型漂移（点击导致页面跳到空白/黑屏）不算一次新故障：
                # 统一按原始类型（登录页）保留，否则去重登记、恢复通知、
                # alert_kinds 白名单都会按新类型错位，甚至被当成「已恢复」。
                if not res.ok and old_kind:
                    res.anomaly = old_kind
                setattr(res, "crop_image", crop)
                analyzed[(ci, idx)] = res
                ctx["screens"][idx - 1] = crop

                info = ctx["auto_refresh"].setdefault(idx, {})
                info.update({"kind": old_kind, "action": "click", "attempts": attempt,
                             "method": method, "evidence": evidence,
                             "result": "recovered" if res.ok else "failed",
                             "alert_required": (not res.ok),
                             "reason": "" if res.ok else "still_anomalous"})
                if res.ok:
                    pending.remove(idx)
                    log.info("[%s] 屏%d 点击画面后已恢复正常（点击前画面已留档 %s）",
                             name, idx, evidence or "未存")
                    stats.setdefault(name, []).append(f"屏{idx} 点击画面后恢复")
                else:
                    log.warning("[%s] 屏%d 点击后仍为「%s」，将按异常处理", name, idx, res.anomaly)

        if pending:
            # 走到这里说明自愈没能恢复（含点击一次都没送出去的情况）。
            # 异常仍留在 analyzed 里，detail 与钉钉说明统一由阶段 3 的
            # apply_selfheal_failure() 生成，这里只补齐失败标记与日志。
            for idx in pending:
                info = ctx["auto_refresh"].setdefault(idx, {})
                info["result"] = "failed"
                info["alert_required"] = True
                if not info.get("reason"):
                    info["reason"] = "still_anomalous"
            detail = (f"点击自愈 {attempts_done} 次后仍异常（将告警）：屏 {sorted(pending)}"
                      if attempts_done else
                      f"点击未能送出，仍按异常告警：屏 {sorted(pending)}")
            stats.setdefault(name, []).append(detail)
    return stats


def apply_selfheal_failure(ctx: dict, anomalies: list, idx: int, crop_img=None) -> None:
    """阶段 3 兜底：登录页点击自愈**失败**的屏，必须进告警链路。

    自愈的语义是「点完真的恢复了才不告警」。只要 ctx.auto_refresh 里该屏
    result="failed"（点击没送出 / 复检截屏失败 / 复检仍是登录页 / 复检异常），
    就保证 anomalies 里有一条该屏的异常，并打上 selfheal_failed 标记，
    供 conclusion_lines() 在钉钉消息里注明「已自动点击自愈 N 次仍未恢复」。

    防御点：即便复检结果因某种原因意外变成 ok，也不会把一条
    「尝试过自愈但没成功」的故障静默掉 —— 这正是历史版本吞掉告警的地方。
    """
    info = (ctx.get("auto_refresh") or {}).get(idx) or {}
    if info.get("action") != "click" or info.get("result") != "failed":
        return
    row = next((a for a in anomalies
                if getattr(a, "screen_index", None) == idx), None)
    if row is None:
        row = detect.Anomaly(
            idx, info.get("kind") or detect.LOGIN,
            "登录画面自动点击自愈失败（复检结果异常）", crop_img)
        anomalies.append(row)
    attempts = int(info.get("attempts") or 1)
    if "自愈" not in (row.detail or ""):
        row.detail = ((row.detail or "") +
                      f"（已自动点击自愈 {attempts} 次仍未恢复）")
    # 动态标记：Anomaly 是普通 dataclass，钉钉消息据此追加说明
    setattr(row, "selfheal_failed", attempts)


def filter_alert_kinds(target: dict, anomalies) -> tuple:
    """按 target.alert_kinds 白名单过滤告警，返回 (可告警列表, 被忽略类型集)。

    用于「个别目标只关心某几类异常」的场景，如 rlogo 只对 blank/crash 告警：
    报表仍记录真实状态，仅钉钉告警被过滤；未配置白名单时不过滤。
    """
    allowed_kinds = target.get("alert_kinds")
    if not (isinstance(allowed_kinds, list) and allowed_kinds):
        return list(anomalies), set()
    allowed = set(allowed_kinds)
    reportable = [a for a in anomalies if getattr(a, "kind", None) in allowed]
    skipped = {a.kind for a in anomalies if getattr(a, "kind", None) not in allowed}
    return reportable, skipped


def filter_acked_anomalies(target_name: str, anomalies, now: dt.datetime,
                           acks_data: dict | None = None) -> tuple:
    """剔除「已人工确认无异常」的异常，返回 (可告警列表, 被剔除列表)。

    人工在钉钉点「确认无异常」后，该 (目标, 屏, 类型) 在静默期内不再进钉钉，
    但报表仍如实记录该异常（记录在 screen_rows 里）。
    """
    kept, acked = [], []
    for a in anomalies:
        if ack.is_acked(target_name, getattr(a, "screen_index", 0), getattr(a, "kind", ""),
                        now, acks_data):
            acked.append(a)
        else:
            kept.append(a)
    return kept, acked


# 各异常类型对应的「恢复按键」：全屏用 F11 退回窗口模式，其余用页面刷新
RECOVERY_KEYS = {
    detect.FULLSCREEN: [["f11"], ["f11", "f5"]],
}


def recover_anomalous_screens(
    contexts,
    analyzed,
    cfg,
    detect_cfg,
    run_ocr,
    baselines,
    baseline_min,
    now,
    refresh_fn=None,
    recapture_fn=None,
    sleep_fn=None,
    click_fn=None,
) -> dict:
    """阶段 2.5：白屏 / 崩溃页自动刷新，刷新后仍异常才留给告警。

    只处理 auto_refresh.kinds 里列出的异常类型（默认 blank / crash / no_page）；
    **crash 强制纳入**，避免配置漏写时「崩溃了却只告警、不尝试刷新」。
    刷新后复检：
      * 恢复正常 -> 结果按 OK 处理（不告警），刷新前画面留档为证据图
      * 仍异常   -> 保留异常，并在判定依据里注明已尝试刷新，随后正常告警

    返回 {目标名: [人类可读的处理摘要]}，供日志/日报使用。
    """
    rcfg = cfg.get("auto_refresh") or {}
    if not rcfg.get("enabled", True):
        return {}
    kinds = set(rcfg.get("kinds") or [])
    # 崩溃页必须尝试刷新：不能因为 kinds 里漏写 crash 就只告警不自救。
    # Chrome「喔唷，崩溃啦！」这类页面靠 F5 / Ctrl+R 常常能直接救回来。
    # 回退开关：config → auto_refresh.crash_always_refresh=false
    if rcfg.get("crash_always_refresh", True):
        kinds.add(detect.CRASH)
    if not kinds:
        return {}
    max_attempts = max(1, int(rcfg.get("max_attempts", 2)))
    wait_s = float(rcfg.get("wait_seconds", 12))
    keys_list = list(rcfg.get("keys") or [["f5"]])
    budget_s = float(rcfg.get("max_total_seconds", 180))
    refresh_fn = refresh_fn or _default_refresh
    recapture_fn = recapture_fn or capture_once
    sleep_fn = sleep_fn or time.sleep

    started = time.time()
    stats: dict[str, list] = {}

    for ci, ctx in enumerate(contexts):
        if ctx.get("error"):
            continue
        target = ctx["target"]
        name = ctx["name"]
        pending = [
            idx for idx in range(1, len(ctx["screens"]) + 1)
            if analyzed.get((ci, idx)) is not None
            and getattr(analyzed[(ci, idx)], "anomaly", None) in kinds
        ]
        if not pending:
            continue
        if time.time() - started > budget_s:
            log.warning("[%s] 自动刷新已用满总时长预算（%ds），跳过该目标", name, int(budget_s))
            stats.setdefault(name, []).append("刷新预算用尽，未尝试")
            continue

        ctx["auto_refresh"] = ctx.get("auto_refresh") or {}
        attempts_done = 0
        # 各屏异常类型可能不同（全屏用 F11 恢复、白屏用 F5），按类型分组处理
        for attempt in range(1, max_attempts + 1):
            if not pending or time.time() - started > budget_s:
                break
            # 崩溃页：第一轮先点一下画面再发刷新键。Chrome 崩溃页的「重新加载」
            # 靠点击更稳，且点击能确保 VNC 窗口拿到键盘焦点（F5 才送得进去）。
            # 回退开关：config → auto_refresh.click_before_crash_refresh=false
            if (attempt == 1 and rcfg.get("click_before_crash_refresh", True)
                    and any(getattr(analyzed.get((ci, i)), "anomaly", "") == detect.CRASH
                            for i in pending)):
                try:
                    cx, cy = _screen_center_ratio(ctx, pending[0])
                    (click_fn or _default_click)(target, cx, cy)
                except Exception as exc:
                    log.debug("[%s] 崩溃页点击失败（忽略，仍会发刷新键）：%s", name, exc)
            # 以第一块待恢复屏的异常类型决定本轮按键序列
            kind0 = getattr(analyzed.get((ci, pending[0])), "anomaly", "") or ""
            if kind0 in RECOVERY_KEYS:
                type_keys = RECOVERY_KEYS[kind0]
            else:
                type_keys = keys_list
            keys = type_keys[min(attempt - 1, len(type_keys) - 1)]
            try:
                ok, method = refresh_fn(target, keys, cfg)
            except Exception as exc:
                log.warning("[%s] 自动刷新调用异常：%s", name, exc)
                ok, method = False, "exception"
            if not ok:
                log.warning("[%s] 自动刷新未能送出按键（%s），跳过刷新", name, method)
                break
            attempts_done = attempt
            log.info("[%s] 检测到 %d 块屏疑似白屏/崩溃，第 %d/%d 次自动刷新（按键 %s，方式 %s，等待 %ds 后复检）",
                     name, len(pending), attempt, max_attempts,
                     "+".join(str(k) for k in keys), method, int(wait_s))
            sleep_fn(wait_s)

            try:
                img = recapture_fn(target, cfg)
            except Exception as exc:
                log.warning("[%s] 自动刷新后重新截屏失败：%s", name, exc)
                continue

            screen_count = len(ctx["screens"])
            screen_size = (int(target.get("screen_width", 1920)),
                           int(target.get("screen_height", 1080)))
            try:
                fresh = detect.split_screens(img, screen_count, screen_size)
            except Exception as exc:
                log.warning("[%s] 自动刷新后切屏失败：%s", name, exc)
                continue

            ctx["full"] = img
            try:
                img.save(ctx["shots"] / "full.png")
            except Exception:
                pass

            for idx in list(pending):
                if idx - 1 >= len(fresh):
                    continue
                old_res = analyzed.get((ci, idx))
                old_crop = getattr(old_res, "crop_image", None)
                old_kind = getattr(old_res, "anomaly", "") or "anomaly"
                evidence = ""
                if old_crop is not None:
                    evidence = f"screen{idx}_{old_kind}_beforerefresh.png"
                    try:
                        old_crop.save(ctx["shots"] / evidence)
                    except Exception:
                        evidence = ""

                crop = fresh[idx - 1]
                key = f"{name}#{idx}"
                baseline = _baseline_of(baselines.get(key, []), baseline_min)
                # 复检时不带 prev_gray：只判断页面本身是否正常，避免「刷新」被当成画面变化
                # 检测配置带上目标级覆盖（否则全屏恢复复检会漏判）
                res = detect.analyze_screen(crop, idx, _merged_detect_cfg(detect_cfg, target),
                                            baseline=baseline,
                                            run_ocr=run_ocr, prev_gray=None)
                setattr(res, "crop_image", crop)
                analyzed[(ci, idx)] = res
                ctx["screens"][idx - 1] = crop

                info = ctx["auto_refresh"].setdefault(idx, {})
                info.update({"kind": old_kind, "attempts": attempt, "method": method,
                             "evidence": evidence,
                             "result": "recovered" if res.ok else "failed"})
                if res.ok:
                    pending.remove(idx)
                    log.info("[%s] 屏%d 自动刷新后已恢复正常（刷新前画面已留档 %s）",
                             name, idx, evidence or "未存")
                    stats.setdefault(name, []).append(f"屏{idx} 自动刷新后恢复")
                else:
                    log.warning("[%s] 屏%d 自动刷新后仍为「%s」，将按异常处理", name, idx, res.anomaly)

        if pending and attempts_done:
            for idx in pending:
                res = analyzed.get((ci, idx))
                if res is not None:
                    res.detail = (res.detail or "") + \
                        f"（已自动刷新页面 {attempts_done} 次仍未恢复）"
            stats.setdefault(name, []).append(f"刷新 {attempts_done} 次后仍异常：屏 {sorted(pending)}")
    return stats


# ---------------------------------------------------------------------------
# 滑动测试（scroll_check）
#
# 背景：rs10（151.14）的「机器人管理与调度平台」页面主体无滚动条（右缘无轨道），
# 但中央地图区对滚轮有稳定的视觉响应（下滚 4 格画面变化 ~3.0%，回位误差 0.0%）。
# 所以「上下活动页面」的判定 = 滚轮交互后画面是否有可观测的变化：
#   下滚 N 格 -> 截图对比（变化 >= min_change_ratio 视为页面可交互）
#   -> 上滚 N 格回位（避免污染巡检的画面变化检测）
# 失败 -> F5 刷新 -> 等页面加载 -> 重测一次；仍失败才告警（告警后已刷新）。
# ---------------------------------------------------------------------------
def _scroll_gray(img) -> np.ndarray:
    return np.asarray(img.convert("L").resize((160, 90), Image.BILINEAR), dtype=np.uint8)


def scroll_test_due(cfg: dict, target: dict, state: dict, now: dt.datetime) -> str | None:
    """判断该目标此刻是否该做滑动测试，返回命中的时间点（如 "09:30"）。

    调度规则：目标配了 scroll_check.times（如 ["09:30","13:00"]），
    当前时间落在某个时间点 ±tolerance_minutes 内、且当天该时间点没做过
    （state["scroll_test_done"]["YYYY-MM-DD HH:MM"] 幂等标记）才执行。
    """
    sc = target.get("scroll_check") or {}
    times = sc.get("times") or []
    if not times:
        return None
    tol = int(sc.get("tolerance_minutes", 5))
    done = state.setdefault("scroll_test_done", {})
    for t in times:
        try:
            hh, mm = int(t.split(":")[0]), int(t.split(":")[1])
        except Exception:
            continue
        sched = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if abs((now - sched).total_seconds()) <= tol * 60:
            key = f"{now.strftime('%Y-%m-%d')} {t}"
            if not done.get(key):
                return t
    return None


def run_scroll_test(
    target: dict,
    cfg: dict,
    now: dt.datetime,
    shots_dir: Path | None = None,
    capture_fn=None,
    wheel_fn=None,
    refresh_fn=None,
    sleep_fn=None,
) -> dict:
    """对单个目标做一轮「上下活动页面」测试。

    返回 {time, result: passed|recovered|failed|skipped, ratio, detail, evidence}
      passed   —— 滚轮后画面有响应（页面可交互）
      recovered—— 第一次失败，F5 刷新后重测通过（不告警，留证据图）
      failed   —— 刷新后重测仍无响应（调用方按 SCROLL_STUCK 告警）
      skipped  —— 窗口找不到 / 无法发送滚轮（不影响告警，detail 说明原因）
    """
    sc = target.get("scroll_check") or {}
    name = target.get("name", target.get("host", ""))
    capture_fn = capture_fn or capture_once
    wheel_fn = wheel_fn or screen_recover.send_wheel_at
    refresh_fn = refresh_fn or _default_refresh
    sleep_fn = sleep_fn or time.sleep

    rx = float(sc.get("pos_x", 960))
    ry = float(sc.get("pos_y", 540))
    notches = int(sc.get("notches", 4))
    min_ratio = float(sc.get("min_change_ratio", 0.015))
    settle = float(sc.get("settle_seconds", 2.0))
    out = {"time": now.strftime("%H:%M"), "result": "skipped", "ratio": None,
           "detail": "", "evidence": ""}

    hits = find_target_windows(target)
    if not hits:
        out["detail"] = "未找到 VNC 窗口，跳过滑动测试"
        return out
    hwnd = int(hits[0][0])
    rw = int(target.get("screen_width", 1920))
    rh = int(target.get("screen_height", 1080))

    def probe() -> tuple[float, Image.Image]:
        """下滚 -> 测变化 -> 上滚回位。返回 (变化比例, 回位后的画面)。

        回位残差过大时补发 F5：把页面拉回初始状态，避免本测试的滚轮
        改变了地图缩放级别，污染下一轮巡检的画面变化检测（误报 BIG_CHANGE）。
        """
        base = capture_fn(target, cfg)
        gb = _scroll_gray(base)
        if not wheel_fn(hwnd, rw, rh, rx, ry, -screen_recover.WHEEL_DELTA, notches, settle):
            return -1.0, base
        down = capture_fn(target, cfg)
        ratio = detect._diff_ratio(_scroll_gray(down), gb)
        wheel_fn(hwnd, rw, rh, rx, ry, screen_recover.WHEEL_DELTA, notches, settle)  # 回位
        back = capture_fn(target, cfg)
        resid = detect._diff_ratio(_scroll_gray(back), gb)
        if resid > 0.01:  # 回位不干净（>1%）
            log.warning("[%s] 滑动测试回位残差 %.1f%%，补发 F5 恢复初始画面",
                        name, resid * 100)
            keys = list((cfg.get("auto_refresh") or {}).get("keys") or [["f5"]])[0]
            try:
                refresh_fn(target, keys, cfg)
                sleep_fn(settle)
            except Exception:
                pass
            back = capture_fn(target, cfg)
        log.info("[%s] 滑动测试：下滚变化 %.1f%%，回位残差 %.1f%%",
                 name, ratio * 100, resid * 100)
        return ratio, back

    try:
        ratio, _ = probe()
    except Exception as exc:
        log.warning("[%s] 滑动测试执行异常：%s", name, exc)
        out["detail"] = f"滑动测试执行异常：{exc}"
        return out
    if ratio < 0:  # 滚轮发送失败（如窗口拿不到焦点）
        out["detail"] = "滚轮无法发送到 VNC 窗口（抢焦点失败）"
        return out
    out["ratio"] = round(ratio, 4)
    if ratio >= min_ratio:
        out["result"] = "passed"
        out["detail"] = f"滚轮交互正常（画面变化 {ratio*100:.1f}% ≥ {min_ratio*100:.1f}%）"
        return out

    # ---- 第一次失败：F5 刷新后再测一次（告警后刷新页面的要求）----
    log.warning("[%s] 滑动测试第一次失败（变化 %.1f%% < %.1f%%），刷新页面后重测",
                name, ratio * 100, min_ratio * 100)
    keys = list((cfg.get("auto_refresh") or {}).get("keys") or [["f5"]])[0]
    try:
        ok, method = refresh_fn(target, keys, cfg)
    except Exception as exc:
        ok, method = False, str(exc)
    if not ok:
        out["result"] = "failed"
        out["detail"] = (f"滚轮交互无响应（变化 {ratio*100:.1f}%），"
                         f"且自动刷新发送失败（{method}）")
        return out
    sleep_fn(float(sc.get("retest_wait_seconds", 12)))
    try:
        ratio2, after = probe()
    except Exception as exc:
        out["result"] = "failed"
        out["detail"] = f"刷新后重测异常：{exc}"
        return out
    out["ratio"] = round(ratio2, 4)
    if ratio2 >= min_ratio:
        out["result"] = "recovered"
        out["detail"] = (f"首次滚轮无响应（{ratio*100:.1f}%），刷新后恢复"
                         f"（{ratio2*100:.1f}%）")
        if shots_dir is not None:
            try:
                after.save(Path(shots_dir) / "scroll_recovered.png")
                out["evidence"] = "scroll_recovered.png"
            except Exception:
                pass
        return out
    out["result"] = "failed"
    out["detail"] = (f"滚轮交互无响应（首次 {ratio*100:.1f}%，刷新后 {ratio2*100:.1f}%，"
                     f"阈值 {min_ratio*100:.1f}%），页面疑似卡死，已自动刷新")
    if shots_dir is not None:
        try:
            after.save(Path(shots_dir) / "scroll_stuck.png")
            out["evidence"] = "scroll_stuck.png"
        except Exception:
            pass
    return out


def run_scroll_tests(
    contexts,
    cfg: dict,
    state: dict,
    now: dt.datetime,
    capture_fn=None,
    scroll_fn=None,
) -> dict[str, dict]:
    """阶段 1.5：对配置了 scroll_check 的目标，在计划时间点做滑动测试。

    返回 {目标名: 测试结果dict}，失败的会由调用方注入 SCROLL_STUCK 告警。
    依赖阶段 1 已建立 VNC 连接（contexts 里已有窗口）。
    """
    results: dict[str, dict] = {}
    for ctx in contexts:
        if ctx.get("error"):
            continue
        target = ctx["target"]
        hit_time = scroll_test_due(cfg, target, state, now)
        if not hit_time:
            continue
        name = ctx["name"]
        log.info("[%s] 到达滑动测试时间点 %s，开始「上下活动页面」测试", name, hit_time)
        try:
            res = (scroll_fn or run_scroll_test)(target, cfg, now,
                                                 shots_dir=ctx["shots"],
                                                 capture_fn=capture_fn)
        except Exception as exc:
            log.exception("[%s] 滑动测试流程异常", name)
            res = {"time": now.strftime("%H:%M"), "result": "skipped",
                   "ratio": None, "detail": f"流程异常：{exc}", "evidence": ""}
        # 幂等标记（无论结果如何，当天该时间点只做一次）
        state.setdefault("scroll_test_done", {})[
            f"{now.strftime('%Y-%m-%d')} {hit_time}"] = True
        res["scheduled"] = hit_time
        ctx["scroll_test"] = res
        results[name] = res
        # 失败后页面已被刷新，重新截图让阶段 2 分析最新画面
        if res.get("result") == "failed":
            try:
                full = (capture_fn or capture_once)(target, cfg)
                full.save(ctx["shots"] / "full.png")
                screen_count = int(target.get("screens", 1))
                screen_size = (int(target.get("screen_width", 1920)),
                               int(target.get("screen_height", 1080)))
                ctx["full"] = full
                ctx["screens"] = detect.split_screens(full, screen_count, screen_size)
            except Exception as exc:
                log.warning("[%s] 滑动测试后补截图失败：%s", name, exc)
    # 顺手清理 30 天前的幂等标记
    done = state.get("scroll_test_done") or {}
    if len(done) > 60:
        cutoff = (now - dt.timedelta(days=30)).strftime("%Y-%m-%d")
        state["scroll_test_done"] = {k: v for k, v in done.items() if k[:10] >= cutoff}
    return results


def run_cycle(
    cfg: dict,
    state: dict,
    now: dt.datetime | None = None,
    force: bool = False,
    trigger: str = "定时巡检",
    send_immediately: bool = True,
    lock_wait: float = 0.0,
) -> list:
    """巡检入口：先按排期判断（含临时暂停/补巡），再抢单实例锁，最后执行。"""
    now = now or dt.datetime.now()
    # 排期判断放在抢锁之前：暂停日/非巡检时段连锁都不碰，日志也更好读
    if not force:
        ok, reason = window_decision(cfg, now)
        if not ok:
            log.info("跳过本轮巡检：%s", reason)
            return []
    if not acquire_cycle_lock(wait_seconds=lock_wait):
        log.warning("已有巡检进程在运行（PID %s），本轮跳过，避免重复连接 VNC / 争抢资源",
                    lock_holder())
        return []
    try:
        return _run_cycle_inner(cfg, state, now=now, force=force,
                                trigger=trigger, send_immediately=send_immediately)
    finally:
        release_cycle_lock()


def _run_cycle_inner(
    cfg: dict,
    state: dict,
    now: dt.datetime | None = None,
    force: bool = False,
    trigger: str = "定时巡检",
    send_immediately: bool = True,
) -> list:
    """跑一轮巡检。

    返回每个目标的处理结果（供日报 / 手动命令汇总），结构：
        {"target":…, "name":…, "anomalies":[…], "shots":Path, "sent":bool,
         "error":str|None, "screens":[{index,status,detail,metrics,ocr,image}]}
    """
    now = now or dt.datetime.now()
    if not force:
        ok, reason = window_decision(cfg, now)
        if not ok:
            log.info("跳过本轮巡检：%s", reason)
            return []

    detect_cfg = cfg.get("detection", {})
    run_ocr = bool(detect_cfg.get("run_ocr", True))
    workers = max(1, int(detect_cfg.get("workers", 4)))
    baselines = state.setdefault("baselines", {})
    baseline_samples = int(detect_cfg.get("baseline_samples", 20))
    baseline_min = int(detect_cfg.get("baseline_min_samples", 5))

    targets = [t for t in cfg.get("targets", []) if t.get("enabled", True)]
    ensure_report_server(cfg)

    # 清理「目标已从配置中删除」的僵尸告警登记：这类目标不再进入巡检循环，
    # 永远走不到 handle_recovery 出表，条目会一直挂着并让该目标的异常被永久静默。
    try:
        valid_names = {t.get("name", t.get("host", "")) for t in targets}
        stale = prune_stale_alert_registry(state, valid_names)
        if stale:
            save_state(state)
    except Exception as exc:                                   # noqa: BLE001
        log.warning("清理僵尸告警登记失败：%s", exc)

    # ---------------- 阶段 1：采集 ----------------
    contexts = []
    for target in targets:
        touch_cycle_lock()          # 慢周期心跳：防止锁被下一个调度实例抢走
        name = target.get("name", target.get("host", "未命名"))
        ctx = {"target": target, "name": name, "shots": archive_dir(target, now),
               "screens": [], "error": None, "full": None}
        try:
            full = capture_once(target, cfg)
            full.save(ctx["shots"] / "full.png")
            screen_count = int(target.get("screens", 1))
            screen_size = (int(target.get("screen_width", 1920)),
                           int(target.get("screen_height", 1080)))
            ctx["full"] = full
            ctx["full_size"] = f"{full.width}x{full.height}"
            ctx["screen_size"] = f"{screen_size[0]}x{screen_size[1]}"
            ctx["screens"] = detect.split_screens(full, screen_count, screen_size)
            log.info("[%s] 截图完成 %s（%d 块屏）", name, full.size, len(ctx["screens"]))
            # 监控完毕把光标停到画面正中（配置 cursor.park_after_inspect 可关）
            park_target_cursor(target, cfg)
        except Exception as exc:
            ctx["error"] = str(exc)
            log.error("[%s] 采集失败：%s", name, exc)
        contexts.append(ctx)

    # ---------------- 阶段 1.5：滑动测试（每天 09:30 / 13:00） ----------------
    # 只对配置了 scroll_check 的目标生效；测试会真实滚动页面，做完回位。
    scroll_results: dict[str, dict] = {}
    try:
        scroll_results = run_scroll_tests(contexts, cfg, state, now)
        for tname, res in scroll_results.items():
            log.info("[%s] 滑动测试@%s -> %s（%s）", tname, res.get("scheduled"),
                     res.get("result"), res.get("detail"))
    except Exception:
        log.exception("滑动测试流程异常（已跳过，不影响正常巡检）")
        scroll_results = {}

    # ---------------- 阶段 2：并发分析 ----------------
    # 上一轮画面快照：state.prev_gray 存灰度小图（base64，用于变化比例计算），
    # data/prev_crops/ 存彩色 jpg（用于变化告警的「前后对比图」）
    prev_gray_state = state.setdefault("prev_gray", {})
    change_alert_on = bool(detect_cfg.get("change_alert", True))
    prev_crops_dir = DATA_DIR / "prev_crops"
    prev_crops_dir.mkdir(parents=True, exist_ok=True)

    # 快照间隔过大（重启 / 隔夜 / 停机）时清空快照，本轮只当基线：
    # 否则早上一开机就会把「夜里内容正常轮换」当成异常变化误报
    try:
        max_gap = max(int(cfg.get("schedule", {}).get("interval_minutes", 5)) * 60 * 3, 900)
        gap_ok = state.get("prev_gray_time") and \
            (now - dt.datetime.fromisoformat(state["prev_gray_time"])).total_seconds() <= max_gap
    except Exception:
        gap_ok = False
    if not gap_ok:
        if prev_gray_state:
            log.info("距上一轮快照超过 %d 秒，画面变化检测重建基线（本轮不对比）", 900)
        prev_gray_state = {}
        state["prev_gray"] = prev_gray_state

    # 上一轮各屏的异常类型（dict: 屏号->kind）：
    #   上一轮是黑屏/空白等异常态 -> 本轮恢复属预期，跳过变化对比（避免恢复被当成变化）
    #   上一轮是 big_change -> 仍正常对比，连续变化不漏报
    prev_status_map = state.get("last_status", {})
    tasks = []
    for ci, ctx in enumerate(contexts):
        if ctx["error"]:
            continue
        # 目标级检测覆盖（如 rs10 的全屏检测、rlogo 的关闭变化检测）
        this_cfg = _merged_detect_cfg(detect_cfg, ctx["target"])
        # 变化检测开关：全局开 且 该目标未单独关闭（detection.change_alert=false）
        tgt_change_on = change_alert_on and bool(this_cfg.get("change_alert", True))
        for idx, crop in enumerate(ctx["screens"], start=1):
            key = f"{ctx['name']}#{idx}"
            baseline = _baseline_of(baselines.get(key, []), baseline_min)
            prev_gray = None
            if tgt_change_on:
                raw = prev_gray_state.get(key)
                if raw:
                    try:
                        prev_gray = np.frombuffer(base64.b64decode(raw), dtype=np.uint8).reshape(90, 160)
                    except Exception:
                        prev_gray = None
                prev_kinds = prev_status_map.get(ctx["name"])
                prev_kind = None
                if isinstance(prev_kinds, dict):
                    # state 落盘 JSON 后屏号键是字符串，两种键都查（历史 str 键兼容）
                    prev_kind = prev_kinds.get(idx) or prev_kinds.get(str(idx))
                elif prev_kinds and (idx in set(prev_kinds) or str(idx) in set(prev_kinds)):
                    prev_kind = "unknown"
                if prev_kind and prev_kind != detect.BIG_CHANGE:
                    prev_gray = None  # 异常态 -> 本轮预期是恢复，不按变化告警
            tasks.append((ci, idx, crop, baseline, this_cfg, run_ocr, prev_gray))

    analyzed: dict[tuple[int, int], object] = {}
    if tasks:
        started = time.time()
        if workers > 1 and len(tasks) > 1:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futures = {ex.submit(_analyze_worker, t): t for t in tasks}
                for fut in as_completed(futures):
                    t = futures[fut]
                    try:
                        analyzed[(t[0], t[1])] = fut.result()
                    except Exception as exc:
                        log.error("屏分析异常（目标#%d 屏%d）：%s", t[0], t[1], exc)
        else:
            for t in tasks:
                analyzed[(t[0], t[1])] = _analyze_worker(t)
        log.info("本轮共分析 %d 块屏，用时 %.1fs（并发 %d）", len(tasks), time.time() - started, workers)

    # ---------------- 阶段 2.5：白屏 / 崩溃 自动刷新恢复 ----------------
    # 需求：页面白屏/崩溃时先自动刷新一次，刷新后仍异常才告警。
    try:
        recover_stats = recover_anomalous_screens(
            contexts, analyzed, cfg, detect_cfg, run_ocr, baselines, baseline_min, now)
        for tname, items in recover_stats.items():
            log.info("[%s] 自动刷新处理：%s", tname, "；".join(items))
    except Exception:
        log.exception("自动刷新流程异常（已跳过，不影响正常告警）")
        recover_stats = {}

    # ---------------- 阶段 2.6：登录页点击自愈 ----------------
    # 需求：遇到登录画面先移动光标到画面正中点一下左键，恢复则不发告警；
    #       仍为登录页才按异常处理。
    try:
        click_stats = recover_login_screens(
            contexts, analyzed, cfg, detect_cfg, run_ocr, baselines, baseline_min, now)
        for tname, items in click_stats.items():
            log.info("[%s] 登录页点击自愈：%s", tname, "；".join(items))
    except Exception:
        log.exception("登录页点击自愈异常（已跳过，不影响正常告警）")
        click_stats = {}

    # 巡检收尾：每块屏都把光标停到画面右侧中央并单击一下（点掉悬停菜单、
    # 也避免鼠标残影留在画面中间）。原来只对「本轮发生过自动刷新/滑动测试」
    # 的目标做，正常屏其实没做收尾；而悬停菜单是每轮都可能出现的，
    # 故改为对所有成功采集的目标执行。位置与是否点击由 config.json → cursor
    # 控制，个别屏仍可用 target["cursor"] 覆盖。
    for ctx in contexts:
        if ctx.get("error"):
            continue
        park_target_cursor(ctx["target"], cfg)

    # ---------------- 阶段 3：汇总 + 留档 + 告警 ----------------
    frame_state = state.setdefault("frame_state", {})
    stale_limit = int(detect_cfg.get("stale_frames_limit", 4))
    need_reconnect = {}
    # 人工确认「无异常」表（本轮读一次，供过滤与报表标注；文件由报表服务写）
    acks_snapshot = ack.load_acks()

    outcomes = []
    for ci, ctx in enumerate(contexts):
        target = ctx["target"]
        name = ctx["name"]
        shots = ctx["shots"]
        screen_rows = []
        anomalies = []

        if ctx["error"]:
            anomalies = [detect.Anomaly(0, detect.CAPTURE_FAIL, ctx["error"], None)]
        else:
            summary_text = []
            # ---- 滑动测试结果注入（每天 09:30 / 13:00 的 scroll_check 轮）----
            # failed -> 追加 SCROLL_STUCK 异常（走正常告警链路，带证据图）
            scroll_res = ctx.get("scroll_test") or None
            if scroll_res and scroll_res.get("result") == "failed":
                ev_img = None
                ev = scroll_res.get("evidence") or ""
                if ev and (shots / ev).exists():
                    try:
                        ev_img = Image.open(shots / ev).convert("RGB")
                    except Exception:
                        ev_img = None
                anomalies.append(detect.Anomaly(
                    1, detect.SCROLL_STUCK,
                    f"{scroll_res.get('detail', '')}（测试时间点 {scroll_res.get('scheduled')}）",
                    ev_img))
                log.warning("[%s] 滑动测试失败，已注入 %s 告警", name, detect.SCROLL_STUCK)
            for idx in range(1, len(ctx["screens"]) + 1):
                res = analyzed.get((ci, idx))
                if res is None:
                    continue
                key = f"{name}#{idx}"
                crop_img = getattr(res, "crop_image", None)
                gray_small = res.metrics.get("gray_small")
                change_ratio = res.metrics.get("change_ratio")

                # 读取上一轮的彩色快照（要在覆盖前读！），供变化对比图用。
                # 必须校验「来源 + 新鲜度」：旧版只按文件名取，停机/隔夜/信号源
                # 切换后会拿到过期甚至别的屏的画面，报表看起来像串屏。
                prev_jpg_img = None
                prev_meta = None
                prev_jpg_path = prev_crops_dir / f"{target_slug(target)}_{idx}.jpg"
                prev_meta_path = prev_crops_dir / f"{target_slug(target)}_{idx}.json"
                if prev_jpg_path.exists() and prev_meta_path.exists():
                    try:
                        meta = json.loads(prev_meta_path.read_text(encoding="utf-8"))
                        age = (now - dt.datetime.fromisoformat(meta["time"])).total_seconds()
                        if (meta.get("slug") == target_slug(target)
                                and int(meta.get("index", -1)) == idx
                                and 0 <= age <= max_gap):
                            prev_jpg_img = Image.open(prev_jpg_path).convert("RGB")
                            prev_meta = meta
                    except Exception:
                        prev_jpg_img = None

                # 把本轮快照存为「上一轮」，供下一轮做变化对比：
                #   数值计算用 base64 灰度小图（state.json）
                #   视觉对比用彩色 jpg（data/prev_crops/）
                if gray_small is not None:
                    try:
                        prev_gray_state[key] = base64.b64encode(
                            np.asarray(gray_small, dtype=np.uint8).tobytes()
                        ).decode("ascii")
                    except Exception:
                        prev_gray_state.pop(key, None)
                    try:
                        snap = crop_img.copy()
                        snap.thumbnail((640, 640))
                        snap.convert("RGB").save(prev_jpg_path, quality=70)
                        prev_meta_path.write_text(
                            json.dumps({"slug": target_slug(target), "index": idx,
                                        "time": now.isoformat(timespec="seconds"),
                                        "target": name}, ensure_ascii=False),
                            encoding="utf-8")
                    except Exception:
                        pass

                # --- 画面冻结检测（安全网）---
                stale = 1
                if crop_img is not None:
                    sig = detect.frame_signature(crop_img)
                    prev = frame_state.get(key) or {}
                    stale = (prev.get("count", 0) + 1) if prev.get("hash") == sig else 1
                    frame_state[key] = {"hash": sig, "count": stale}
                    if stale == stale_limit:
                        log.warning(
                            "[%s] 屏%d 连续 %d 轮画面完全无变化，疑似 VNC 未刷新，"
                            "将强制重连该目标以排除", name, idx, stale)
                        need_reconnect[name] = target
                    elif stale == stale_limit + 2:
                        log.warning(
                            "[%s] 屏%d 重连后画面仍无变化，判定该屏内容本身就是静态的，"
                            "不再强制重连", name, idx)

                img_name = ""
                if res.ok:
                    samples = baselines.setdefault(key, [])
                    samples.append(res.metrics["edge_density"])
                    baselines[key] = samples[-baseline_samples:]
                    status = "OK"
                else:
                    status = res.anomaly
                    if crop_img is not None:
                        img_name = f"screen{idx}_{res.anomaly}.png"
                        try:
                            crop_img.save(shots / img_name)
                        except Exception:
                            img_name = ""
                    anomalies.append(detect.Anomaly(idx, res.anomaly, res.detail, crop_img))

                # 自愈失败的屏：无论复检结果如何，都保证有一条异常进告警链路
                apply_selfheal_failure(ctx, anomalies, idx, crop_img)

                # 自动恢复的屏：按正常处理，附「异常时」证据图与说明
                ar_info = (ctx.get("auto_refresh") or {}).get(idx) or {}
                row_detail = res.detail or ("画面正常" if res.ok else "")
                if ar_info.get("result") == "recovered":
                    kind_label = detect.TYPE_LABEL.get(ar_info.get("kind", ""), "异常页面")
                    if ar_info.get("action") == "click":
                        row_detail = (f"检测到{kind_label}，已移动鼠标到画面正中点击后恢复正常"
                                      f"（截图为异常时画面，未告警）")
                    else:
                        row_detail = f"检测到{kind_label}，已自动刷新页面后恢复正常（截图为刷新前画面，未告警）"
                    img_name = ar_info.get("evidence") or ""
                elif (ar_info.get("result") == "failed"
                      and ar_info.get("action") == "click"):
                    kind_label = detect.TYPE_LABEL.get(ar_info.get("kind", ""), "异常页面")
                    row_detail = (f"检测到{kind_label}，已自动点击画面正中 "
                                  f"{int(ar_info.get('attempts') or 1)} 次仍未恢复"
                                  f"（{ar_info.get('reason') or '复检仍异常'}，已告警）")
                # 画面变化检测的数值留在报表里（即使没到阈值也展示）
                cr_txt = f" 变化={change_ratio*100:.1f}%" if change_ratio is not None else ""
                summary_text.append(f"屏{idx}:{status}{cr_txt}")
                log.info(
                    "[%s] 屏%d -> %s  mean=%s std=%s edge=%s colors=%s 静止轮数=%d%s",
                    name, idx, status, res.metrics["mean"], res.metrics["std"],
                    res.metrics["edge_density"], res.metrics["unique_colors"], stale, cr_txt,
                )
                if res.text:
                    log.debug("[%s] 屏%d OCR: %s", name, idx, res.text[:300])
                # metrics 里带 ndarray（gray_small/prev_gray），写盘前必须剔除
                safe_metrics = {k: v for k, v in res.metrics.items()
                                if k not in ("gray_small", "prev_gray")}
                # BIG_CHANGE：留档三张图——前后对比拼图 + 上一轮、本轮独立截图
                prev_image = cur_image = ""
                if status == detect.BIG_CHANGE and crop_img is not None:
                    if prev_jpg_img is not None:
                        try:
                            # 用真实彩色「上一轮 vs 本轮」拼对比图，一眼看出改了哪里
                            cmp_img = Image.new("RGB", (prev_jpg_img.width + crop_img.width + 36,
                                                        max(prev_jpg_img.height, crop_img.height) + 40),
                                                (14, 14, 18))
                            d = ImageDraw.Draw(cmp_img)
                            d.text((12, 8), "上一轮", fill=(255, 200, 80), font=detect._load_font(28))
                            d.text((prev_jpg_img.width + 24, 8),
                                   f"本轮（变化 {change_ratio*100:.1f}%）",
                                   fill=(120, 220, 140), font=detect._load_font(28))
                            cmp_img.paste(prev_jpg_img, (12, 40))
                            cmp_img.paste(crop_img, (prev_jpg_img.width + 24, 40))
                            img_name = f"screen{idx}_{res.anomaly}.png"
                            cmp_img.save(shots / img_name)
                        except Exception as exc:
                            log.debug("变化对比图生成失败：%s", exc)
                        # 上一轮独立截图（prev_jpg_img 是 640 宽的上一轮快照）
                        try:
                            prev_image = f"screen{idx}_{res.anomaly}_prev.png"
                            prev_jpg_img.save(shots / prev_image)
                        except Exception:
                            prev_image = ""
                    # 本轮独立截图（全分辨率原图）
                    try:
                        cur_image = f"screen{idx}_{res.anomaly}_cur.png"
                        crop_img.convert("RGB").save(shots / cur_image)
                    except Exception:
                        cur_image = ""
                screen_rows.append({
                    "index": idx,
                    "status": status.lower() if status != "OK" else "ok",
                    "detail": row_detail,
                    "metrics": safe_metrics,
                    "ocr": (res.text or "")[:400],
                    "image": img_name,
                    "prev_image": prev_image,
                    "cur_image": cur_image,
                    "prev_time": (prev_meta or {}).get("time", ""),
                    "prev_slug": (prev_meta or {}).get("slug", ""),
                    "stale": stale,
                    "auto_refresh": ar_info.get("result", ""),
                    # 已人工确认「无异常」（静默期内不再钉钉告警，报表仍记录）
                    "acked": bool(not res.ok and ack.is_acked(name, idx, status, now, acks_snapshot)),
                })
            log.info("[%s] 本轮结果：%s", name, "  ".join(summary_text))

        # 状态一览图（正常也留档，日报和详情页都要用）
        report_img = ""
        if ctx["screens"]:
            try:
                overview = detect.build_wall_report(
                    ctx["screens"],
                    [analyzed.get((ci, i)) or detect.ScreenResult(index=i)
                     for i in range(1, len(ctx["screens"]) + 1)],
                    cols=3, max_width=1600,
                    when=f"{name}  {now.strftime('%Y-%m-%d %H:%M:%S')}",
                )
                overview.save(shots / "report.png")
                report_img = "report.png"
            except Exception as exc:
                log.warning("[%s] 状态一览图生成失败：%s", name, exc)

        # 写记录 + 详情页
        record = {
            "target": name,
            "slug": target_slug(target),
            "host": target.get("host", ""),
            "date": now.strftime("%Y-%m-%d"),
            "time": now.strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": trigger,
            "screen_total": int(target.get("screens", 1)),
            "screen_size": ctx.get("screen_size", ""),
            "full_size": ctx.get("full_size", ""),
            "status": "error" if ctx["error"] else ("anomaly" if anomalies else "ok"),
            "error": ctx["error"],
            "full_img": "full.png" if ctx["full"] is not None else "",
            "report_img": report_img,
            "screens": screen_rows,
            # 自动刷新记录：{屏号: {kind, attempts, method, result, evidence}}
            "auto_refresh": {str(k): v for k, v in (ctx.get("auto_refresh") or {}).items()},
            # 滑动测试记录（scroll_check 轮次才有）
            "scroll_test": ctx.get("scroll_test") or None,
        }
        try:
            reporting.write_record(shots, record)
        except Exception as exc:
            log.warning("[%s] 写巡检记录失败：%s", name, exc)

        sent = False
        # 告警类型白名单：target.alert_kinds（如 rlogo 只对 blank/crash 告警）。
        # 报表仍记录真实状态，仅钉钉告警被过滤。
        reportable, skipped_kinds = filter_alert_kinds(target, anomalies)
        if skipped_kinds:
            log.info("[%s] 告警白名单过滤：忽略异常 %s（仅告警 %s）",
                     name, sorted(skipped_kinds), target.get("alert_kinds"))
        # 人工确认「无异常」的异常：静默期内不再钉钉告警（报表照常记录）
        reportable, acked_now = filter_acked_anomalies(name, reportable, now, acks_snapshot)
        if acked_now:
            log.info("[%s] 已人工确认无异常，本轮跳过告警：%s", name,
                     [f"屏{a.screen_index} {a.kind}" for a in acked_now])
        pending = [a for a in reportable if not in_cooldown(state, name, a, cfg, now)]
        # 未恢复的持续性异常不再重复告警（同一故障只报一次，恢复时才有恢复通知）。
        # 报表照常记录真实状态，只是不再重复推钉钉。
        if pending:
            dup = [a for a in pending if already_alerted_unresolved(state, name, a)]
            if dup:
                pending = [a for a in pending if a not in dup]
                log.info("[%s] 持续异常已告警且未恢复，本轮不重复告警：%s",
                         name, [f"屏{a.screen_index} {a.kind}" for a in dup])
        if pending:
            aok, awhy = alert_window_decision(cfg, now)
            if send_immediately and not aok:
                # 告警时间窗（09:30）前：只监控 + 自动恢复 + 写报表。
                # 不 mark_cooldown / 不登记 active_alerts —— 异常持续到 09:30 后
                # 由下一轮正常告警；期间自行恢复则一条消息都不发。
                log.info("[%s] %s：本轮 %d 处异常只记录与自动恢复，不发钉钉",
                         name, awhy, len(pending))
            elif send_immediately:
                for a in pending:
                    mark_cooldown(state, name, a, now)
                sent = send_alert(target, pending, cfg, state, now, shots, trigger=trigger)
                if sent:
                    # 登记到 active_alerts：恢复通知只对这些真正发出去的告警生效
                    _register_active_alerts(state, name, pending, now)

        handle_recovery(target, anomalies, cfg, state, now)

        touch_cycle_lock()          # 阶段 3 也续心跳
        outcomes.append({
            "target": target, "name": name, "host": target.get("host", ""),
            "anomalies": anomalies, "pending": pending, "shots": shots,
            "sent": sent, "error": ctx["error"], "screens": screen_rows,
            "report_img": report_img,
        })

    # 画面疑似冻结的目标：关掉连接，让下一轮重新建立，强制刷新一次
    for name, tgt in need_reconnect.items():
        log.warning("[%s] 关闭 VNC 连接，下一轮重建以排除「画面未刷新」", name)
        try:
            close_target_viewers(tgt)
        except Exception:
            pass

    # 记录快照时间：下一轮用它判断间隔是否过大（过大则重建变化检测基线）
    state["prev_gray_time"] = now.isoformat(timespec="seconds")
    save_state(state)
    try:
        keep_days = int(cfg.get("storage", {}).get("shots_keep_days", 7))
        removed = prune_shots(keep_days)
        if removed:
            log.info("本轮清理了 %d 个过期留档目录（保留 %d 天）", removed, keep_days)
    except Exception as exc:
        log.warning("清理过期截图失败：%s", exc)
    try:
        reporting.rebuild_index(BASE_DIR / "shots", cfg)
    except Exception as exc:
        log.warning("刷新报表首页失败：%s", exc)
    return outcomes


def in_cooldown(state: dict, target_name: str, anomaly, cfg: dict, now: dt.datetime) -> bool:
    """同一异常 1 小时内只告警一次。

    冷却窗口 alert.cooldown_minutes（默认 60 分钟）。注意与「持续异常不重发」
    的区别：这里控制的是同一条异常重复告警的间隔上限。
    """
    mins = float(cfg.get("alert", {}).get("cooldown_minutes", 60))
    if mins <= 0:
        return False
    key = f"{target_name}#{anomaly.screen_index}#{anomaly.kind}"
    last = state.setdefault("cooldowns", {}).get(key)
    if not last:
        return False
    try:
        last_dt = dt.datetime.fromisoformat(last)
    except Exception:
        return False
    return (now - last_dt).total_seconds() < mins * 60


def already_alerted_unresolved(state: dict, target_name: str, anomaly) -> bool:
    """该异常是否「已经告警过且尚未恢复」——是则不再重复发送。

    背景：持续性异常（内容缺失/白屏/崩溃…）在页面没恢复前会一直命中，
    而冷却窗口只有 60 分钟 → 冷却一过就再报一次，出现两条内容几乎一样的
    告警（如「边缘密度 0.02241 / 0.02242」这种同一次故障被拆成多条）。

    告警登记表 state.active_alerts 正是为此存在：告警发出成功才登记，
    该屏恢复正常（或人工确认无异常）时才出表。只要同屏同类型的条目还在表里，
    就说明这条告警还没「结束」，再报就是重复打扰。

    与 in_cooldown 的分工：
      * in_cooldown —— 时间维度的重复抑制（同一异常最短间隔）
      * 本函数 —— 生命周期维度的重复抑制（未恢复就不重复报）

    BIG_CHANGE 是一次性事件（不登记、无「恢复」），不参与本判断。
    """
    if getattr(anomaly, "kind", "") == detect.BIG_CHANGE:
        return False
    registry = (state.get("active_alerts") or {}).get(target_name) or {}
    idx = int(anomaly.screen_index)
    info = registry.get(idx)
    if info is None:
        # state.json 落盘后屏号键会变成字符串（历史数据）→ 补一次字符串键查找，
        # 否则这条异常会被当成「没告警过」而重复打扰。
        info = registry.get(str(idx))
    if not info:
        return False
    # 同屏不同类型（blank → low_content）视为新问题，仍需告警
    return info.get("kind") == anomaly.kind


def prune_stale_alert_registry(state: dict, valid_names) -> int:
    """清理「目标已不存在」的僵尸告警登记条目，返回清理条数。

    目标从 config.json 里删掉后，它不会再进入巡检循环，也就永远不会走到
    handle_recovery 出表 → 登记条目会永远挂着，还会让该目标的异常被误判为
    「已告警未恢复」而永久静默。这里按当前有效目标名单清理。
    """
    valid = set(valid_names or ())
    registry_all = state.get("active_alerts")
    if not isinstance(registry_all, dict):
        return 0
    removed = 0
    for tname in list(registry_all.keys()):
        if tname in valid:
            continue
        entries = registry_all.pop(tname) or {}
        n = len([k for k, v in entries.items() if isinstance(v, dict) and v.get("kind")])
        if n:
            log.info("清理僵尸告警登记（目标已不在配置中）：%s（%d 条）", tname, n)
        removed += n
    return removed


def mark_cooldown(state: dict, target_name: str, anomaly, now: dt.datetime) -> None:
    key = f"{target_name}#{anomaly.screen_index}#{anomaly.kind}"
    state.setdefault("cooldowns", {})[key] = now.isoformat(timespec="seconds")


def alert_locator(anomaly, total: int) -> str:
    if not anomaly.screen_index:
        return "整机（采集失败）"
    return f"第 {anomaly.screen_index} 屏" if total > 1 else "整屏"


def conclusion_lines(target, anomalies, now, trigger, shots_dir, cfg, header: str = "") -> list:
    """统一的「结论 + 网页链接」消息体。"""
    name = target.get("name", target.get("host", ""))
    host = target.get("host", "")
    total = int(target.get("screens", 1))
    bad = list(anomalies)

    if header:
        lines = [header, ""]
    else:
        lines = ["### 🚨 大屏巡检异常" if bad else "### ✅ 大屏巡检正常", ""]
    if bad:
        lines.append(f"**结论**：发现 **{len(bad)}** 处异常")
    else:
        lines.append(f"**结论**：**全部正常**（共 {total} 块屏）")
    lines.append(f"**目标**：{name}（{host}）")
    lines.append(f"**时间**：{now.strftime('%Y-%m-%d %H:%M:%S')}")
    if trigger:
        lines.append(f"**触发**：{trigger}")
    if bad:
        lines.append("")
        lines.append("**异常清单**：")
        for a in bad[:8]:
            line = f"- {alert_locator(a, total)}：**{a.label}**"
            # 自愈失败的异常额外说明：让运维一眼看出系统已经尝试过点击恢复
            attempts = getattr(a, "selfheal_failed", 0)
            if attempts:
                line += f"（已自动点击自愈 {attempts} 次仍未恢复）"
            lines.append(line)
        if len(bad) > 8:
            lines.append(f"- …另有 {len(bad) - 8} 处，详见网页")
    lines.append("")
    lines.append(f"👉 [**查看巡检详情（含截图）**]({report_url(cfg, shots_dir)})（免密直达）")
    if bad:
        lines.append(f"👉 [打开告警中心查看 / 人工确认]({platform_alert_url(cfg)})")
    lines.append("")
    lines.append("> 由展厅大屏自动巡检程序上报")
    return lines


def _maybe_embed_image(target, anomalies, cfg, now, shots_dir) -> str:
    """可选：把截图直接嵌进钉钉消息（alert.embed_image=true 时启用）。"""
    al = cfg.get("alert", {})
    if not al.get("embed_image"):
        return ""
    app_cfg = al.get("app", {})
    app = alerting.DingTalkApp(app_cfg.get("client_id", ""), app_cfg.get("client_secret", ""))
    if not app.enabled:
        return ""
    total = int(target.get("screens", 1))
    with_crop = [a for a in anomalies if a.crop is not None][:int(al.get("max_images_per_alert", 3))]
    if not with_crop:
        return ""
    pic = detect.build_alert_image(Image.new("RGB", (10, 10)), with_crop, total, max_width=1600)
    if shots_dir:
        try:
            pic.save(shots_dir / "alert.png")
        except Exception:
            pass
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    tmp_pic = TMP_DIR / f"alert_{os.getpid()}_{now.strftime('%H%M%S')}.png"
    pic.save(tmp_pic)
    media_id = app.upload_image(str(tmp_pic))
    return app.image_url(media_id) if media_id else ""


def send_alert(target, anomalies, cfg, state, now, shots_dir=None, trigger="定时巡检") -> bool:
    al = cfg.get("alert", {})
    name = target.get("name", target.get("host", ""))
    webhook = alerting.DingTalkWebhook(
        webhook_url=al.get("webhook_url", ""),
        secret=al.get("sign_secret", ""),
        at_mobiles=al.get("at_mobiles", []),
        at_all=bool(al.get("at_all", False)),
    )
    lines = conclusion_lines(target, anomalies, now, trigger, shots_dir, cfg)
    if anomalies:
        img = _maybe_embed_image(target, anomalies, cfg, now, shots_dir)
        if img:
            lines += ["", f"![异常截图]({img})"]

    title = (f"大屏告警：{name} 异常 {len(anomalies)} 处" if anomalies
             else f"大屏巡检正常：{name}")

    # 「确认无异常」按钮：人工现场确认后点一下，该告警立即解除并静默一段时间
    buttons = []
    if anomalies and al.get("ack_secret"):
        try:
            silence_h = int(al.get("ack_silence_hours", ack.DEFAULT_SILENCE_HOURS))
            buttons = ack.build_ack_buttons(
                report_base_url(cfg), al.get("ack_secret", ""), name, anomalies,
                int(target.get("screens", 1)))
            if buttons:
                lines += ["",
                          f"> 现场确认画面没问题？点下方按钮「确认无异常」："
                          f"该告警立即解除，{silence_h} 小时内同类异常不再打扰（报表仍记录）。"]
        except Exception as exc:
            log.warning("生成「确认无异常」按钮失败：%s", exc)
            buttons = []

    if buttons:
        if img:
            log.warning("告警同时开了 embed_image 且带确认按钮：actionCard 对图片支持有限，"
                        "截图可能不显示（建议保持 alert.embed_image=false，用网页链接看图）")
        ok = webhook.send_action_card(title, "\n".join(lines), buttons)
    else:
        ok = webhook.send_markdown(title, "\n".join(lines))
    if ok:
        log.info("钉钉告警已发送（%d 处异常%s）", len(anomalies),
                 "，带确认按钮" if buttons else "")
    else:
        log.error("钉钉告警发送失败：%s", webhook.last_error)
    return ok


def handle_recovery(target, anomalies, cfg, state, now) -> None:
    """恢复通知：只对「真正发出过告警」的异常发，且一条告警对应一条恢复。

    告警登记表 state.active_alerts：{目标名: {屏号: {kind, since, notified_at}}}
      - 发送告警成功 -> 登记到表（_register_active_alerts，在 send_alert 成功后调用）
      - 本轮该屏恢复正常 -> 对登记表里的条目发恢复通知（引用原告警的时间与类型），
        发送后立即从表里删除 —— 保证一条告警只对应一条恢复，不会重复发
      - BIG_CHANGE 是一次性事件，不发恢复（新画面即新常态）
    注意键统一转 int：state 落盘 JSON 后屏号会变字符串，历史版本正是
    「'1'(str) - 1(int) 集合差集恒非空」导致持续异常每轮误发恢复通知。
    """
    name = target.get("name", target.get("host", ""))
    total = int(target.get("screens", 1))
    bad_now = {int(a.screen_index) for a in anomalies}
    registry: dict = state.setdefault("active_alerts", {}).setdefault(name, {})

    # 兼容历史数据：把 str 屏号键归一化成 int
    if registry and any(not isinstance(k, int) for k in list(registry.keys())):
        registry = {int(k): v for k, v in registry.items()}
        state["active_alerts"][name] = registry

    # 人工确认「无异常」的条目：静默出表。确认那一刻已经发过「告警已解除」通知，
    # 之后页面真的恢复时不再补发一条恢复消息（避免同一告警两次通知）。
    try:
        acks_snapshot = ack.load_acks()
    except Exception:
        acks_snapshot = {}
    acked_keys = {i for i in list(registry.keys())
                  if ack.is_acked(name, i, (registry.get(i) or {}).get("kind", ""), now,
                                  acks_snapshot)}
    for i in acked_keys:
        registry.pop(i, None)
    if acked_keys:
        log.info("[%s] 屏%s 已人工确认无异常，告警登记出表（不再补发恢复通知）",
                 name, sorted(acked_keys))

    recovered = sorted(set(registry.keys()) - bad_now)
    # 仍在异常的屏不动；轮次间异常类型变化（如 blank -> low_content）不打扰
    if recovered:
        if not cfg.get("alert", {}).get("notify_recovery", True):
            # 不发恢复通知，也要把表清掉，避免下次误发
            for i in recovered:
                registry.pop(i, None)
            return
        al = cfg.get("alert", {})
        webhook = alerting.DingTalkWebhook(
            webhook_url=al.get("webhook_url", ""),
            secret=al.get("sign_secret", ""),
            at_mobiles=al.get("at_mobiles", []),
            at_all=False,
        )
        lines = ["### ✅ 大屏告警恢复", ""]
        lines.append(f"**监控目标**：{name}")
        if total > 1:
            where = "、".join(f"第 {i} 屏" for i in recovered)
        else:
            where = "整屏"
        lines.append(f"**恢复范围**：{where}")
        lines.append(f"**恢复时间**：{now.strftime('%Y-%m-%d %H:%M:%S')}")
        lines.append("")
        lines.append("**对应的原告警**：")
        for i in recovered:
            info = registry.get(i) or {}
            kind = info.get("kind", "未知异常")
            since = info.get("since", "")
            label = detect.TYPE_LABEL.get(kind, kind)
            when = dt.datetime.fromisoformat(since).strftime("%m-%d %H:%M") if since else "—"
            scope = f"第 {i} 屏" if total > 1 else "整屏"
            lines.append(f"- {scope} **{label}**（告警于 {when}）")
        lines += ["", "> 由展厅大屏自动巡检程序上报"]
        if webhook.send_markdown(f"大屏恢复：{name}", "\n".join(lines)):
            log.info("已发送恢复通知（对应 %d 条原告警）：%s", len(recovered), recovered)
        # 无论发送成败都出表：发送失败重试没有意义（下一轮还会进入这里但表已清）
        for i in recovered:
            registry.pop(i, None)

    # last_status 仍保留：阶段 2 用它判断「上一轮异常->本轮恢复属预期」
    state.setdefault("last_status", {})[name] = {a.screen_index: a.kind for a in anomalies}


def _register_active_alerts(state: dict, target_name: str, anomalies, now: dt.datetime) -> None:
    """告警真正发送成功后，登记到 active_alerts 表（供恢复通知一一对应）。"""
    registry: dict = state.setdefault("active_alerts", {}).setdefault(target_name, {})
    for a in anomalies:
        # BIG_CHANGE 不登记：一次性事件，不存在「恢复」一说
        if a.kind == detect.BIG_CHANGE:
            continue
        info = registry.get(int(a.screen_index))
        if info and info.get("kind") == a.kind:
            # 同一条持续异常的重复告警（冷却到期重发），保留最初的告警时间
            info["last_notified"] = now.isoformat(timespec="seconds")
        else:
            registry[int(a.screen_index)] = {
                "kind": a.kind,
                "since": now.isoformat(timespec="seconds"),
                "last_notified": now.isoformat(timespec="seconds"),
            }


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------
def selftest() -> int:
    """合成几张典型异常图，验证检测逻辑。"""
    from PIL import ImageDraw

    def make(kind: str) -> Image.Image:
        img = Image.new("RGB", (1920, 1080), (18, 18, 22))
        d = ImageDraw.Draw(img)
        font_big = detect._load_font(64)
        font_mid = detect._load_font(40)
        if kind == "no_page":
            img = Image.new("RGB", (1920, 1080), (0, 0, 0))
        elif kind == "blank":
            img = Image.new("RGB", (1920, 1080), (250, 250, 250))
        elif kind == "login":
            img = Image.new("RGB", (1920, 1080), (245, 246, 248))
            d = ImageDraw.Draw(img)
            d.rectangle([660, 300, 1260, 800], fill=(255, 255, 255), outline=(220, 220, 220), width=2)
            d.text((760, 350), "欢迎登录", fill=(30, 30, 30), font=font_big)
            d.text((720, 480), "用户名", fill=(80, 80, 80), font=font_mid)
            d.rectangle([720, 530, 1200, 590], outline=(200, 200, 200), width=2)
            d.text((720, 630), "密码", fill=(80, 80, 80), font=font_mid)
            d.rectangle([720, 680, 1200, 740], outline=(200, 200, 200), width=2)
            d.text((720, 760), "记住我    忘记密码", fill=(120, 120, 120), font=font_mid)
        elif kind == "crash":
            img = Image.new("RGB", (1920, 1080), (250, 250, 250))
            d = ImageDraw.Draw(img)
            d.text((560, 480), "无法访问此网站", fill=(60, 60, 60), font=font_big)
            d.text((560, 580), "ERR_CONNECTION_TIMED_OUT", fill=(140, 140, 140), font=font_mid)
        elif kind == "healthy":
            img = Image.new("RGB", (1920, 1080), (16, 22, 34))
            d = ImageDraw.Draw(img)
            import random

            random.seed(7)
            for i in range(220):
                x = random.randint(20, 1880)
                y = random.randint(20, 1040)
                d.rectangle([x, y, x + random.randint(10, 60), y + random.randint(4, 14)],
                            fill=(random.randint(40, 200), random.randint(80, 220),
                                  random.randint(60, 200)))
            for i in range(40):
                y = random.randint(40, 1040)
                d.line([20, y, 1900, y + random.randint(-30, 30)],
                       fill=(random.randint(60, 200), 200, 120), width=2)
            d.text((40, 30), "K8S Dashboard  overview  cpu  memory  node  online", fill=(230, 230, 230),
                   font=font_mid)
        return img

    cases = {
        "no_page": (detect.NO_PAGE, "黑屏/无画面"),
        "blank": (detect.BLANK, "纯白空白页"),
        "login": (detect.LOGIN, "登录页"),
        "crash": (detect.CRASH, "浏览器报错页"),
        "healthy": (None, "正常监控仪表盘"),
    }
    out_dir = BASE_DIR / "logs" / "selftest"
    out_dir.mkdir(parents=True, exist_ok=True)
    passed = 0
    cfg = DEFAULT_CONFIG["detection"]
    print("=" * 68)
    for kind, (expect, desc) in cases.items():
        img = make(kind)
        img.save(out_dir / f"{kind}.png")
        res = detect.analyze_screen(img, 1, cfg, baseline=None, run_ocr=True)
        got = res.anomaly
        ok = got == expect
        passed += 1 if ok else 0
        print(f"[{'PASS' if ok else 'FAIL'}] {desc:<18} 期望={expect} 实际={got}  {res.detail[:50]}")
    print("=" * 68)
    print(f"自检结果：{passed}/{len(cases)} 通过，样例图见 {out_dir}")
    return 0 if passed == len(cases) else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def cmd_test_alert(cfg: dict) -> int:
    al = cfg.get("alert", {})
    webhook = alerting.DingTalkWebhook(
        webhook_url=al.get("webhook_url", ""),
        secret=al.get("sign_secret", ""),
        at_mobiles=al.get("at_mobiles", []),
        at_all=bool(al.get("at_all", False)),
    )
    if not webhook.enabled:
        print("配置里还没有填写群机器人 Webhook 地址（config.json -> alert.webhook_url），无法发送。")
        return 2

    now = dt.datetime.now()

    # 找一张示例图随消息发出，验证「带截图告警」的图片链路
    sample = BASE_DIR / "logs" / "selftest" / "login.png"
    if not sample.exists():
        cands = sorted((BASE_DIR / "shots").glob("*/*/full.png"))
        sample = cands[-1] if cands else None
    image_url = ""
    image_note = "（未找到可用的示例截图，本次仅发送文字）"
    if sample and Path(sample).exists():
        app_cfg = al.get("app", {})
        app = alerting.DingTalkApp(app_cfg.get("client_id", ""), app_cfg.get("client_secret", ""))
        if app.enabled:
            pic = Image.open(sample).convert("RGB")
            if pic.width > 1600:
                pic = pic.resize((1600, int(pic.height * 1600 / pic.width)), Image.LANCZOS)
            TMP_DIR.mkdir(parents=True, exist_ok=True)
            tmp = TMP_DIR / f"test_{now.strftime('%H%M%S')}.png"
            pic.save(tmp)
            media_id = app.upload_image(str(tmp))
            if media_id:
                image_url = app.image_url(media_id)
                image_note = f"示例截图：`{sample}`"
            else:
                image_note = "⚠️ 截图上传钉钉失败，请检查应用的媒体上传权限"
        else:
            image_note = "未配置应用 Client ID/Secret，无法随消息发送截图"

    lines = [
        "### ✅ 大屏巡检告警链路测试",
        "",
        f"**发送时间**：{now.strftime('%Y-%m-%d %H:%M:%S')}",
        f"**巡检时间窗**：周一至周五 09:30 - 18:00，每 5 分钟一轮",
        f"**监控目标**：{', '.join(t.get('name', t.get('host', '')) for t in cfg.get('targets', [])) or '（未配置）'}",
        "",
        "**说明**：这是一条测试消息，用于验证钉钉告警通道是否正常。",
        "",
        image_note,
    ]
    if image_url:
        lines += ["", f"![示例截图]({image_url})"]
    lines += ["", "> 由展厅大屏自动巡检程序上报"]

    ok = webhook.send_markdown("大屏巡检告警链路测试", "\n".join(lines))
    print("发送成功" if ok else f"发送失败：{webhook.last_error}")
    return 0 if ok else 1


def cmd_simulate_alert(cfg: dict) -> int:
    """用合成画面模拟一次真实异常告警，用于预览告警格式（不会真的巡检）。"""
    from PIL import ImageDraw

    total = int(cfg.get("targets", [{}])[0].get("screens", 6))
    target = cfg.get("targets", [{}])[0] if cfg.get("targets") else {"name": "测试目标", "host": "203.0.113.0"}

    sample_dir = BASE_DIR / "logs" / "selftest"
    sample_dir.mkdir(parents=True, exist_ok=True)
    login_img = sample_dir / "login.png"
    blank_img = sample_dir / "blank.png"
    if not login_img.exists():
        img = Image.new("RGB", (1920, 1080), (245, 246, 248))
        d = ImageDraw.Draw(img)
        d.rectangle([660, 300, 1260, 800], fill=(255, 255, 255), outline=(220, 220, 220), width=2)
        d.text((760, 350), "欢迎登录", fill=(30, 30, 30), font=detect._load_font(64))
        d.text((720, 480), "用户名", fill=(80, 80, 80), font=detect._load_font(40))
        d.text((720, 630), "密码", fill=(80, 80, 80), font=detect._load_font(40))
        img.save(login_img)
    if not blank_img.exists():
        Image.new("RGB", (1920, 1080), (8, 8, 10)).save(blank_img)

    anomalies = [
        detect.Anomaly(3, detect.LOGIN, "识别到登录表单特征：用户名+密码（模拟数据）",
                       Image.open(login_img).convert("RGB")),
        detect.Anomaly(5, detect.NO_PAGE, "整屏近乎纯黑（亮度均值 8.0，标准差 1.2），判定为无信号 / 黑屏（模拟数据）",
                       Image.open(blank_img).convert("RGB")),
    ]
    now = dt.datetime.now()
    shots = archive_dir(target, now)
    # 留档 + 生成详情页，保证钉钉里的链接点开有内容
    overview = detect.build_wall_report(
        [Image.new("RGB", (1920, 1080), (16, 22, 34))] * total,
        [detect.ScreenResult(index=i) for i in range(1, total + 1)],
        cols=3, max_width=1600,
        when=f"{target.get('name', '')}  {now.strftime('%Y-%m-%d %H:%M:%S')}",
    )
    overview.save(shots / "report.png")
    record = {
        "target": target.get("name", ""), "slug": target_slug(target),
        "host": target.get("host", ""), "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%Y-%m-%d %H:%M:%S"), "trigger": "模拟告警",
        "screen_total": total, "screen_size": "1920x1080", "full_size": "—",
        "status": "anomaly", "error": None, "report_img": "report.png",
        "full_img": "",
        "screens": [
            {"index": i, "status": "ok", "detail": "画面正常", "metrics": {},
             "ocr": "", "image": ""} for i in range(1, total + 1)
        ],
    }
    for a in anomalies:
        if 1 <= a.screen_index <= total:
            fn = f"screen{a.screen_index}_{a.kind}.png"
            a.crop.save(shots / fn)
            record["screens"][a.screen_index - 1].update(
                {"status": a.kind, "detail": a.detail, "image": fn}
            )
    reporting.write_record(shots, record)
    reporting.rebuild_index(BASE_DIR / "shots", cfg)

    send_alert(target, anomalies, cfg, {}, now, shots, trigger="模拟告警")
    print("模拟告警已发送（若已配置 Webhook）。详情页：", report_url(cfg, shots))
    return 0


def cmd_send_snapshot(cfg: dict, only_target: str = "") -> int:
    """立即抓取当前监控画面，推一条「结论 + 网页链接」到钉钉（人工查看用）。"""
    now = dt.datetime.now()
    state = load_state()

    run_cfg = cfg
    if only_target:
        picked = [t for t in cfg.get("targets", [])
                  if only_target in (t.get("name", ""), t.get("host", ""))]
        if not picked:
            print(f"没有匹配的监控目标：{only_target!r}")
            return 2
        run_cfg = json.loads(json.dumps(cfg))
        run_cfg["targets"] = picked

    al = cfg.get("alert", {})
    webhook = alerting.DingTalkWebhook(
        webhook_url=al.get("webhook_url", ""),
        secret=al.get("sign_secret", ""),
        at_mobiles=al.get("at_mobiles", []),
        at_all=False,
    )
    if not webhook.enabled:
        print("配置里还没有填写群机器人 Webhook 地址（config.json -> alert.webhook_url）。")
        return 2

    outcomes = run_cycle(run_cfg, state, now=now, force=True,
                         trigger="手动推送", send_immediately=False, lock_wait=90)
    if not outcomes:
        print("没有可推送的目标。")
        return 2

    rc = 0
    for o in outcomes:
        lines = conclusion_lines(
            o["target"], o["anomalies"], now, "手动推送", o["shots"], cfg,
            header="### 📺 大屏当前画面",
        )
        if webhook.send_markdown(f"大屏画面：{o['name']}", "\n".join(lines)):
            print(f"[{o['name']}] 已推送到钉钉，留档：{o['shots']}")
        else:
            print(f"[{o['name']}] 推送失败：{webhook.last_error}")
            rc = 1
    return rc


def daily_due(cfg: dict, state: dict, now) -> bool:
    """常驻巡检里判断「这一轮该发日报、而不是巡检」。

    日报总开关（alert.daily_report.enabled）关掉后恒为 False —— 2026-09-22 起
    单独的大屏巡检日报已取消，展厅大屏的情况统一并进 IT统一运维平台的
    「IT统一运维日报」（mon_daily.py，覆盖四类监控）。届时巡检循环也**不再被日报
    顶掉一轮**，每 5 分钟照常巡检。
    """
    dr = (cfg.get("alert") or {}).get("daily_report") or {}
    if not dr.get("enabled", True) or not within_window(cfg, now):
        return False
    try:
        hh, mm = str(dr.get("time", "09:30")).split(":")
        return (now.time() >= dt.time(int(hh), int(mm))
                and state.get("last_daily_report") != now.strftime("%Y-%m-%d"))
    except Exception:
        return False


def cmd_daily_report(cfg: dict, force: bool = False) -> int:
    """每天固定时间发一次巡检日报：无论正常与否都发，结论 + 网页链接。"""
    now = dt.datetime.now()
    state = load_state()
    today = now.strftime("%Y-%m-%d")
    dr_time = str(cfg.get("alert", {}).get("daily_report", {}).get("time", "09:30"))

    # 日报总开关（2026-09-22）：单独的大屏巡检日报已取消 —— 展厅大屏并入
    # IT统一运维平台的「IT统一运维日报」。要恢复只需把 config.json 里
    # alert.daily_report.enabled 改回 true；应急人工补发用 --daily-report --force
    # （force 不受本开关限制，也不写「今天已发」标记）。
    dr_cfg = (cfg.get("alert") or {}).get("daily_report") or {}
    if not force and not dr_cfg.get("enabled", True):
        log.info("大屏巡检日报已停用（alert.daily_report.enabled=false），跳过；"
                 "统一日报见 IT统一运维平台")
        return 0

    # 临时暂停日（schedule.skip_dates）：连日报一起停，避免发一份「没巡检过」的日报。
    # 需要人工补发时用 --daily-report --force。
    if not force:
        skip = {str(d) for d in ((cfg.get("schedule") or {}).get("skip_dates") or [])}
        if today in skip:
            log.info("今天（%s）在 schedule.skip_dates 里（临时暂停巡检），日报跳过", today)
            return 0

    if not force and state.get("last_daily_report") == today:
        log.info("今天（%s）的巡检日报已经发过了，跳过", today)
        return 0

    al = cfg.get("alert", {})
    webhook = alerting.DingTalkWebhook(
        webhook_url=al.get("webhook_url", ""),
        secret=al.get("sign_secret", ""),
        at_mobiles=al.get("at_mobiles", []),
        at_all=bool(al.get("at_all", False)),
    )
    if not webhook.enabled:
        print("配置里还没有填写群机器人 Webhook 地址（config.json -> alert.webhook_url）。")
        return 2

    trigger = "每日巡检日报"
    # 2026-09-21 起：日报**不再自己跑一轮检测**（检测程序只有巡检调度一个，
    # 之前日报在 09:30 再跑一轮会和即时告警重复推送同一条异常）。
    # 改为汇总「今天 00:00 ～ 现在」的巡检记录：告警时间窗（09:30）之前的异常
    # 只在日报出现一次，09:30 之后的异常由即时告警推送，两边天然不重叠。
    today_recs = [r for r in reporting.load_records(BASE_DIR / "shots", limit=600)
                  if str(r.get("date") or "") == today]
    if not today_recs and not force:
        # 兜底：今天一条记录都没有（如程序刚部署/异常停摆）→ 补跑一轮再汇总
        log.info("今天还没有巡检记录，日报前先补跑一轮（不发即时告警）")
        run_cycle(cfg, state, now=now, force=True,
                  trigger=trigger, send_immediately=False, lock_wait=240)
        today_recs = [r for r in reporting.load_records(BASE_DIR / "shots", limit=600)
                      if str(r.get("date") or "") == today]

    sched_cfg = cfg.get("schedule", {})
    rounds = len({str(r.get("time", "")) for r in today_recs})
    targets_today = len({r.get("target", "") for r in today_recs})

    # 异常聚合：目标 + 屏 + 类型 -> 首次/轮数；已即时告警的标注时间
    cooldowns = state.get("cooldowns", {}) or {}
    agg = {}
    for r in sorted(today_recs, key=lambda x: str(x.get("time", ""))):
        tname = r.get("target", "")
        tm = str(r.get("time", ""))[11:16]
        for s in (r.get("screens") or []):
            kind = s.get("status")
            if not kind or kind == "ok":
                continue
            key = (tname, int(s.get("screen") or 1), kind)
            ent = agg.setdefault(key, {"first": tm, "count": 0, "alerted": ""})
            ent["count"] += 1
    for (tname, scr, kind), ent in agg.items():
        ts = str(cooldowns.get(f"{tname}#{scr}#{kind}") or "")
        if ts.startswith(today):
            ent["alerted"] = ts[11:16]

    bad_count = len(agg)
    bad_target_names = sorted({k[0] for k in agg})
    total_screens = sum(int(t.get("screens", 1)) for t in cfg.get("targets", []))
    screens_map = {t.get("name", ""): int(t.get("screens", 1))
                   for t in cfg.get("targets", [])}

    since = now - dt.timedelta(hours=24)
    alerts_24h = 0
    for _k, v in state.get("cooldowns", {}).items():
        try:
            if dt.datetime.fromisoformat(v) >= since:
                alerts_24h += 1
        except Exception:
            continue

    lines = [
        "### 📋 大屏巡检日报",
        "",
        f"**结论**：{'✅ 全部正常' if not bad_count else f'🔴 发现 {bad_count} 处异常（{len(bad_target_names)} 个目标）'}",
        f"**巡检时间**：{now.strftime('%Y-%m-%d %H:%M:%S')}",
        f"**今日巡检**：{rounds} 轮 · {targets_today} 个目标 / {total_screens} 块屏",
    ]
    if bad_count:
        lines.append("")
        lines.append("**异常清单**（截至现在，含已恢复）：")
        for (tname, scr, kind), ent in sorted(agg.items(), key=lambda kv: kv[1]["first"]):
            label = detect.TYPE_LABEL.get(kind, kind)
            total = screens_map.get(tname, 1)
            loc = f"第 {scr} 屏" if total > 1 else "整屏"
            if ent["alerted"]:
                mark = f"已于 {ent['alerted']} 钉钉告警"
            else:
                mark = "告警时间窗（09:30）前发现，未单独告警"
            lines.append(f"- {tname} · {loc}：**{label}**"
                         f"（首次 {ent['first']}，共 {ent['count']} 轮；{mark}）")
    else:
        lines += ["", "各目标画面均正常：无空白页、无崩溃页、无黑屏/无信号、无登录提示。"]
    lines += [
        "",
        f"**近 24 小时告警次数**：{alerts_24h}",
        "",
        f"👉 [**查看巡检总览（含截图）**]({index_url(cfg)})",
        "",
        "> 由展厅大屏自动巡检程序上报",
    ]

    ok = webhook.send_markdown(f"大屏巡检日报 {now.strftime('%m-%d %H:%M')}", "\n".join(lines))
    if ok:
        # 关键：只有到点（或过点）才占用「当天已发」名额。
        # 否则像凌晨手动测试这种提前发送，会把当天的正式日报名额顶掉，
        # 导致 09:30 的任务被幂等保护拦下、一条也发不出去（已踩过）。
        due_now = False
        try:
            hh, mm = str(dr_time).split(":")
            due_now = now.time() >= dt.time(int(hh), int(mm))
        except Exception:
            due_now = True
        if due_now:
            state["last_daily_report"] = today
            save_state(state)
            log.info("巡检日报已发送（今日 %d 轮 / %d 处异常）", rounds, bad_count)
        else:
            log.info(
                "巡检日报已发送（今日 %d 轮 / %d 处异常）；当前 %s 早于日报时间 %s，"
                "本次为提前手动发送，不占用今天的名额，%s 仍会按点发送",
                rounds, bad_count, now.strftime("%H:%M"), dr_time, dr_time,
            )
    else:
        log.error("巡检日报发送失败：%s", webhook.last_error)
    return 0 if ok else 1


def cmd_status(cfg: dict) -> int:
    state = load_state()
    print("时间窗：", cfg["schedule"])
    print("当前是否在巡检窗口：", within_window(cfg))
    print("日报设置：", cfg.get("alert", {}).get("daily_report"),
          " 上次已发：", state.get("last_daily_report", "无"))
    holder = lock_holder()
    print("巡检锁：", f"被 PID {holder} 持有" if holder else "空闲")
    print("报表服务：", report_base_url(cfg),
          " 端口是否在监听：",
          _port_open("203.0.113.1", int(cfg.get("report", {}).get("port", 8080))))
    print("告警冷却记录：")
    for k, v in sorted(state.get("cooldowns", {}).items()):
        print(f"  {k}  ->  {v}")
    print("画面基线：")
    for k, v in sorted(state.get("baselines", {}).items()):
        print(f"  {k}  样本数={len(v)}")
    return 0


def cmd_loop(cfg: dict) -> int:
    interval = int(cfg.get("schedule", {}).get("interval_minutes", 5))
    log.info("进入常驻模式，巡检间隔 %s 分钟；时间窗 %s", interval, cfg["schedule"])
    while True:
        started = time.time()
        try:
            now = dt.datetime.now()
            state = load_state()
            if daily_due(cfg, state, now):
                log.info("到日报时间，本轮改为发送巡检日报")
                cmd_daily_report(cfg, force=False)
            else:
                run_cycle(cfg, state)
            # 播控电脑事件日志监控（硬件/Chrome 错误聚合告警）：独立节流，不在巡检窗口内也扫
            try:
                if eventlog_monitor.due(cfg):
                    r = eventlog_monitor.run(cfg, send=True)
                    for s in r.get("scanned") or []:
                        log.info("[事件日志] %s(%s) 拉取 %s 条 | 硬件 %s / Chrome %s | 达标 %s 类%s",
                                 s["target"], s["host"], s["total"], s["hardware"],
                                 s["chrome"], len(s["hits"]),
                                 (" | 错误: " + s["error"]) if s["error"] else "")
                        for g in s.get("hits") or []:
                            log.info("[事件日志]   %s %s #%s x%d 最近 %s",
                                     g["cat"], g["provider"], g["event_id"],
                                     g["count"], g["last"])
                    if r.get("sent"):
                        log.info("[事件日志] 已发送聚合告警卡")
            except Exception:
                log.exception("事件日志监控异常（不影响巡检）")
        except Exception:
            log.exception("本轮巡检出现未捕获异常")
        elapsed = time.time() - started
        time.sleep(max(5, interval * 60 - elapsed))
        cfg = load_config()  # 支持运行中改配置
        # 巡检间隔也跟着刷新：平台 /config 改了「展厅大屏巡检间隔」后下一轮就生效，
        # 不用重启服务（原来 interval 只在启动时读一次）
        interval = int((cfg.get("schedule") or {}).get("interval_minutes", interval) or interval)


# ---------------------------------------------------------------------------
# 巡检间隔节流（--once 模式）
# ---------------------------------------------------------------------------
LAST_CYCLE_PATH = DATA_DIR / "last_cycle.json"


def _last_cycle_end() -> dt.datetime | None:
    """上一轮巡检的结束时间（用于按 interval_minutes 节流）。"""
    try:
        if not LAST_CYCLE_PATH.exists():
            return None
        d = json.loads(LAST_CYCLE_PATH.read_text(encoding="utf-8"))
        return dt.datetime.fromisoformat(str(d.get("end_at") or ""))
    except Exception:
        return None


def _save_cycle_end(now: dt.datetime) -> None:
    """记录本轮巡检结束时间，供下一轮做间隔判断。"""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = LAST_CYCLE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"end_at": now.isoformat(timespec="seconds"),
                                   "end_ts": now.timestamp()}, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(LAST_CYCLE_PATH)
    except Exception as exc:                                  # noqa: BLE001
        log.debug("记录巡检结束时间失败：%s", exc)


def skip_by_interval(cfg: dict, now: dt.datetime | None = None) -> bool:
    """按 schedule.interval_minutes 判断本轮是否该真跑巡检。

    Windows 计划任务固定每分钟拉起一次本程序（间隔写死在任务触发器里），
    真正决定节奏的是这里 —— 平台「展厅大屏巡检间隔」改完下发到本机 config.json 后，
    下一个检查点就生效，不必再改计划任务。
    """
    now = now or dt.datetime.now()
    raw = (cfg.get("schedule") or {}).get("interval_minutes")
    # 注意别用 `or 10`：配置成 0 时会被当成 falsy 兜底成 10，语义就错了
    every = int(raw) if raw not in (None, "") else 10
    if every <= 0:
        return False
    last = _last_cycle_end()
    if last is None:
        return False
    age = (now - last).total_seconds() / 60.0
    if age < every:
        log.info("未到巡检间隔（已过 %.1f 分钟 < %d 分钟），跳过本轮", age, every)
        return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="展厅大屏 VNC 定时截图巡检")
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true", help="跑一轮巡检后退出")
    g.add_argument("--loop", action="store_true", help="常驻运行，按间隔循环")
    g.add_argument("--daily-report", action="store_true", help="跑一轮巡检并发送日报（正常也发）")
    g.add_argument("--test-alert", action="store_true", help="发送测试告警")
    g.add_argument("--send-snapshot", action="store_true", help="抓取当前画面并立即推送到钉钉")
    g.add_argument("--simulate-alert", action="store_true", help="用合成异常画面模拟一次真实告警")
    g.add_argument("--selftest", action="store_true", help="用合成图自检检测逻辑")
    g.add_argument("--status", action="store_true", help="打印当前状态")
    parser.add_argument("--force", action="store_true",
                        help="忽略时间窗限制；对 --daily-report 表示忽略当天已发判断")
    parser.add_argument("--target", default="", help="只处理名称/地址匹配该关键字的目标")
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    args = parser.parse_args()

    setup_logging(args.verbose)
    cfg = load_config()

    if args.selftest:
        return selftest()
    if args.status:
        return cmd_status(cfg)
    if args.test_alert:
        return cmd_test_alert(cfg)
    if args.send_snapshot:
        return cmd_send_snapshot(cfg, args.target)
    if args.simulate_alert:
        return cmd_simulate_alert(cfg)
    if args.daily_report:
        return cmd_daily_report(cfg, force=args.force)

    if args.loop:
        return cmd_loop(cfg)

    # 计划任务每分钟拉起一次本程序；由这里按 schedule.interval_minutes 决定这一轮
    # 是否真跑，使「展厅大屏巡检间隔」配置（平台可改并下发）真正控制实际节奏。
    if not args.force and skip_by_interval(cfg):
        return 0

    outcomes = run_cycle(cfg, load_state(), force=args.force)
    bad = sum(len(o["anomalies"]) for o in outcomes)
    log.info("本轮巡检完成：%d 个目标 / %d 块屏，%d 处异常",
             len(outcomes), sum(len(o["screens"]) for o in outcomes), bad)
    _save_cycle_end(dt.datetime.now())
    # 播控电脑事件日志监控（硬件/Chrome 错误聚合告警）：--once 模式也顺带跑，
    # 由 due() 按 scan_interval_minutes 节流；异常不影响巡检结果
    try:
        if eventlog_monitor.due(cfg):
            r = eventlog_monitor.run(cfg, send=True)
            for s in r.get("scanned") or []:
                log.info("[事件日志] %s(%s) 拉取 %s 条 | 硬件 %s / Chrome %s | 达标 %s 类%s",
                         s["target"], s["host"], s["total"], s["hardware"],
                         s["chrome"], len(s["hits"]),
                         (" | 错误: " + s["error"]) if s["error"] else "")
                for g in s.get("hits") or []:
                    log.info("[事件日志]   %s %s #%s x%d 最近 %s",
                             g["cat"], g["provider"], g["event_id"], g["count"], g["last"])
            if r.get("sent"):
                log.info("[事件日志] 已发送聚合告警卡")
    except Exception:
        log.exception("事件日志监控异常（不影响巡检）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
