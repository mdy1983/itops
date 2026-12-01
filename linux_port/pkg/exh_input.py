# -*- coding: utf-8 -*-
"""
exh_input.py — Linux 输入层（替代 Windows 版 screen_recover.py）

原来的实现靠 Win32 的 SetForegroundWindow + keybd_event / mouse_event；
这里换成 xdotool 对着 Wine 里的 RealVNC Viewer 窗口操作，
由 Viewer 把键盘/鼠标事件转发给远端大屏：

    刷新页面    xdotool windowfocus <win>; xdotool key F5 / ctrl+r
    定点点击    xdotool mousemove --window <win> x y; xdotool click 1
    滚轮        xdotool mousemove --window <win> x y; xdotool click 4|5

坐标口径与 Windows 版一致：
  * move_pointer / click_at / park_* 用的是「窗口比例」(0~1)；
  * send_wheel_at 用的是「远端像素坐标」(rx, ry) + 远端分辨率。

窗口 id 在 Linux 下就是 X window id（数字字符串），每个目标一个独立 Xvfb 显示，
显示号从 exh_screen 的会话表里查。
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time

import exh_screen

log = logging.getLogger("exh.input")

WHEEL_DELTA = 120

# 配置里的按键名 -> xdotool 键名
KEY_MAP = {
    "f1": "F1", "f5": "F5", "f11": "F11", "f12": "F12",
    "esc": "Escape", "escape": "Escape",
    "enter": "Return", "return": "Return",
    "space": "space", "tab": "Tab", "backspace": "BackSpace",
    "ctrl": "ctrl", "control": "ctrl", "shift": "shift", "alt": "alt",
    "home": "Home", "end": "End",
    "pagedown": "Next", "pageup": "Prior",
}

_last_click_at = [0.0]          # 真机测试用：记录最近一次点击位置
_last_wheel = [None]


def combo_to_xdo(keys) -> str:
    """["ctrl","r"] -> "ctrl+r"；无法识别的按键忽略。"""
    parts = []
    for k in keys or []:
        name = str(k).strip().lower()
        if re.fullmatch(r"[a-z0-9]", name):
            parts.append(name)
        elif name in KEY_MAP:
            parts.append(KEY_MAP[name])
    return "+".join(parts)


def combo_to_vks(keys) -> list:
    """保留 Windows 版的名字，返回 xdotool 键名列表。"""
    out = []
    for k in keys or []:
        name = str(k).strip().lower()
        if re.fullmatch(r"[a-z0-9]", name):
            out.append(name)
        elif name in KEY_MAP:
            out.append(KEY_MAP[name])
    return out


# ---------------------------------------------------------------------------
# 基础执行
# ---------------------------------------------------------------------------
def _env_of(win) -> dict:
    env = dict(os.environ)
    disp = exh_screen.display_for_window(win)
    if disp:
        env["DISPLAY"] = disp
    return env


def _xdo(args, win=None, timeout=10.0):
    env = _env_of(win) if win else dict(os.environ)
    try:
        p = subprocess.run(["xdotool"] + [str(a) for a in args],
                           capture_output=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, env=env)
        return p.returncode, p.stdout.decode("utf-8", "replace"), \
            p.stderr.decode("utf-8", "replace")
    except Exception as exc:
        return -1, "", str(exc)


def focus_window(win) -> bool:
    """把输入焦点给到窗口，并**确认焦点真的落上去了**。

    Xvfb 上没有窗口管理器（`xdotool windowactivate` 会因缺 _NET_ACTIVE_WINDOW 失败），
    只能靠 XSetInputFocus。实测：焦点没设置时 `xdotool key` 发的键到不了远端，
    设置后 F11/滚轮/点击都能生效。
    """
    if not win:
        return False
    rc, out, _ = _xdo(["getwindowfocus"], win, timeout=5)
    if rc == 0 and out.strip() == str(win):
        return True
    for args in (["windowfocus", win], ["windowfocus", "--sync", win]):
        rc, _, _ = _xdo(args, win, timeout=8)
        if rc != 0:
            continue
        rc2, out2, _ = _xdo(["getwindowfocus"], win, timeout=5)
        if rc2 == 0 and out2.strip() == str(win):
            return True
    return False


def client_rect_screen(win) -> tuple:
    """返回 (窗口左上角屏坐标 x, y, 窗口宽, 窗口高)。

    注意必须带上该窗口所在 X 显示的 DISPLAY —— 每个目标一个独立 Xvfb，
    忘了传会拿到 (0,0,0,0)，表现就是「光标停放/点击静默失败」。
    """
    geo = exh_screen.window_geometry(str(win), exh_screen.display_for_window(win))
    if not geo:
        return 0, 0, 0, 0
    return geo[0], geo[1], geo[2], geo[3]


# ---------------------------------------------------------------------------
# 刷新
# ---------------------------------------------------------------------------
def refresh_window(win, keys) -> tuple:
    """给指定窗口发刷新按键。返回 (是否成功, 方式说明)。

    首选「抢焦点 + XTEST 发键」（实测 F11 能造成 40% 画面变化，确实到远端了）；
    抢不到焦点时退回 XSendEvent 直接投递给窗口（效果弱一些，聊胜于无）。
    """
    combo = combo_to_xdo(keys)
    if not win or not combo:
        return False, "no-key"
    if focus_window(win):
        rc, _, err = _xdo(["key", "--clearmodifiers", combo], win, timeout=10)
        if rc == 0:
            return True, "xdotool"
        log.debug("xdotool key %s 失败：%s", combo, err.strip()[:120])
    rc, _, err = _xdo(["key", "--window", win, "--clearmodifiers", combo], win, timeout=10)
    if rc == 0:
        return True, "xsend"
    log.debug("xdotool key --window 失败：%s", err.strip()[:120])
    return False, "failed"


def refresh_target(target: dict, keys, cfg: dict | None = None, finder=None) -> tuple:
    """找到目标对应的 VNC 窗口并发送刷新按键。"""
    win, why = _target_win(target, finder)
    if not win:
        return False, why
    ok, method = refresh_window(win, keys)
    log.info("向窗口 win=%s 发送刷新按键 %s -> %s(%s)",
             win, "+".join(str(k) for k in (keys or [])),
             "成功" if ok else "失败", method)
    return ok, method


# ---------------------------------------------------------------------------
# 滚轮
# ---------------------------------------------------------------------------
def send_wheel_at(win, remote_w: int, remote_h: int,
                  rx: float, ry: float, delta: int, notches: int = 4,
                  settle: float = 2.0) -> bool:
    """把滚轮事件发到远端坐标 (rx, ry)（单位：远端像素）。

    delta<0 = 向下滚（xdotool click 5），delta>0 = 向上滚（click 4）。
    """
    if not win:
        return False
    focus_window(win)     # 尽力抢焦点；滚轮/点击靠指针位置投递，不因焦点失败而失败
    x, y, cw, ch = client_rect_screen(win)
    if cw <= 0 or ch <= 0:
        return False
    px = int(min(1.0, max(0.0, float(rx) / max(1, remote_w))) * cw)
    py = int(min(1.0, max(0.0, float(ry) / max(1, remote_h))) * ch)
    rc, _, _ = _xdo(["mousemove", "--window", win, px, py], win, timeout=8)
    if rc != 0:
        log.debug("滚轮定位失败 win=%s", win)
        return False
    time.sleep(0.25)
    btn = "5" if int(delta) < 0 else "4"
    for _ in range(max(1, int(notches))):
        _xdo(["click", btn], win, timeout=8)
        time.sleep(0.2)
    _last_wheel[0] = (win, px, py, btn, int(notches))
    time.sleep(max(0.0, settle))
    return True


# ---------------------------------------------------------------------------
# 光标停放 / 定点点击
# ---------------------------------------------------------------------------
def move_pointer(win, rx: float, ry: float, settle: float = 0.12) -> bool:
    """把光标移到窗口比例位置 (rx, ry)。返回是否成功。"""
    if not win:
        return False
    focus_window(win)     # 尽力抢焦点；鼠标事件靠指针位置投递，不需要焦点
    x, y, cw, ch = client_rect_screen(win)
    if cw <= 0 or ch <= 0:
        return False
    px = int(min(1.0, max(0.0, float(rx))) * cw)
    py = int(min(1.0, max(0.0, float(ry))) * ch)
    rc, _, _ = _xdo(["mousemove", "--window", win, px, py], win, timeout=8)
    if rc != 0:
        return False
    if settle:
        time.sleep(settle)
    return True


def click_at(win, rx: float = 0.5, ry: float = 0.5, settle: float = 0.4) -> bool:
    """把光标移到 (rx, ry) 后点一次鼠标左键。"""
    if not move_pointer(win, rx, ry):
        return False
    rc, _, _ = _xdo(["click", "1"], win, timeout=8)
    if rc != 0:
        return False
    _last_click_at[0] = time.time()
    if settle:
        time.sleep(settle)
    return True


def park_cursor(win, mode: str = "center",
                to_ratio=(0.5, 0.5), from_ratio=(0.94, 0.5),
                steps: int = 8, settle: float = 0.1) -> bool:
    """巡检收尾把光标停到画面正中（sweep 模式沿途触发移动事件，清 hover 层）。"""
    if str(mode).lower() == "sweep":
        if not move_pointer(win, float(from_ratio[0]), float(from_ratio[1]), settle=0.08):
            return False
        n = max(1, int(steps))
        x1, y1 = float(to_ratio[0]), float(to_ratio[1])
        x0, y0 = float(from_ratio[0]), float(from_ratio[1])
        for i in range(1, n + 1):
            t = i / float(n)
            if not move_pointer(win, x0 + (x1 - x0) * t, y0 + (y1 - y0) * t,
                                settle=0.05 if i < n else settle):
                return False
        return True
    return move_pointer(win, float(to_ratio[0]), float(to_ratio[1]), settle=settle)


# ---------------------------------------------------------------------------
# 面向 target 的封装（签名与 Windows 版一致）
# ---------------------------------------------------------------------------
def _target_win(target: dict, finder=None):
    """找目标对应的 VNC 窗口；找不到返回 (None, 原因)。"""
    if finder is None:
        finder = exh_screen.find_target_windows
    try:
        hits = finder(target) or []
    except Exception as exc:
        log.warning("窗口查找失败：%s", exc)
        return None, "finder-error"
    if not hits:
        return None, "window-not-found"
    return hits[0][0], ""


def park_target(target: dict, cfg: dict | None = None, finder=None) -> tuple:
    """按 cfg["cursor"] 把光标停放到目标画面（巡检收尾用）。

    目标级覆盖：target["cursor"] 浅合并到全局 cfg["cursor"] 之上，
    用于「只对某几块屏特殊处理」。例如腾讯云控制台那几块屏的
    「全部云产品」悬停菜单会盖住 dashboard，需要在收尾时移到画面右边中间
    并单击一下（点空白处）把菜单关掉：

        "cursor": {"to_ratio": [0.94, 0.5], "click_after_park": true}

    也支持多个点击点（多联屏每块都要清一次）：
        "cursor": {"to_ratio": [0.99, 0.5], "click_points": [[0.157,0.5],[0.823,0.5],[0.99,0.5]]}
    """
    ccfg = dict((cfg or {}).get("cursor") or {})
    ccfg.update(target.get("cursor") or {})          # 目标级覆盖
    if not ccfg.get("park_after_inspect", True):
        return False, "disabled"
    win, why = _target_win(target, finder)
    if not win:
        log.warning("光标停放跳过：%s", why)
        return False, why
    mode = str(ccfg.get("mode", "center"))
    to_ratio = tuple(ccfg.get("to_ratio") or (0.5, 0.5))
    from_ratio = tuple(ccfg.get("from_ratio") or (0.94, 0.5))
    settle = float(ccfg.get("settle", 0.1))
    ok = park_cursor(win, mode=mode, to_ratio=to_ratio, from_ratio=from_ratio,
                     steps=int(ccfg.get("steps", 8)), settle=settle)

    # 「移过去 + 单击」：点掉远端页面自己弹出来的悬浮菜单
    # （2026-09-23：腾讯云控制台「全部云产品」菜单悬停即展开、盖住 dashboard，点空白处可关）
    points = ccfg.get("click_points")
    if points is None and ccfg.get("click_after_park"):
        points = [to_ratio]
    clicked = 0
    for p in (points or []):
        try:
            rx, ry = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError):
            continue
        if click_at(win, rx, ry, settle=settle):
            clicked += 1
        time.sleep(0.25)
    if clicked and points:
        # 点完停在最后一个点击点，别再滑回菜单区域
        try:
            move_pointer(win, float(points[-1][0]), float(points[-1][1]), settle=settle)
        except Exception:
            pass
    log.info("巡检收尾停放光标 win=%s 模式=%s -> %s（%.0f%%,%.0f%%）%s",
             win, mode, "成功" if ok else "失败",
             float(to_ratio[0]) * 100, float(to_ratio[1]) * 100,
             ("；已在 %d 个点单击（清悬浮菜单）" % clicked) if clicked else "")
    return ok, ("parked+click" if clicked else ("parked" if ok else "failed"))


def click_target(target: dict, cfg: dict | None = None, finder=None,
                 rx: float = 0.5, ry: float = 0.5) -> tuple:
    """把光标移到目标画面 (rx, ry)（默认正中）并点一次左键。"""
    win, why = _target_win(target, finder)
    if not win:
        log.warning("点击画面跳过：%s", why)
        return False, why
    ok = click_at(win, rx, ry)
    log.info("向画面点击 win=%s（%.0f%%,%.0f%%）-> %s",
             win, float(rx) * 100, float(ry) * 100, "成功" if ok else "失败")
    return ok, "clicked" if ok else "failed"
