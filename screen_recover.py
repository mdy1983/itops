# -*- coding: utf-8 -*-
"""
screen_recover.py — 白屏 / 崩溃页自动刷新 + 滚轮交互

把刷新按键（F5 / Ctrl+R）送进远端大屏：VNC Viewer 会把本机键盘事件转发给远端，
所以只要让 VNC 窗口拿到焦点再发按键，远端浏览器就会刷新页面。

发送策略（按可靠性依次降级）：
  1. 抢焦点（AttachThreadInput + SetForegroundWindow）→ keybd_event 发按键
     仅当确认前台窗口就是目标窗口时才发送，避免按键落到别人窗口里；
  2. 直接向 VNC 顶层窗口及其子窗口 PostMessage WM_KEYDOWN / WM_KEYUP
     （不需要焦点，但部分程序不处理 WM_ 键盘消息）。

任一路径成功即返回 True；全部失败返回 False（调用方照常告警）。
"""

from __future__ import annotations

import ctypes
import logging
import time
from ctypes import wintypes

log = logging.getLogger("vncmon.recover")

SW_RESTORE = 9
KEYEVENTF_KEYUP = 0x0002
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_WHEEL = 0x0800
WHEEL_DELTA = 120

# 支持的按键 -> 虚拟键码
VK_CODES = {
    "f5": 0x74, "f11": 0x7A, "f12": 0x7B, "f1": 0x70,
    "esc": 0x1B, "escape": 0x1B, "enter": 0x0D, "return": 0x0D,
    "space": 0x20, "tab": 0x09, "backspace": 0x08,
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12,
    "home": 0x24, "end": 0x23, "pagedown": 0x22, "pageup": 0x21,
    "r": 0x52, "b": 0x42, "n": 0x4E, "w": 0x57,
}

_is_windows = hasattr(ctypes, "WinDLL")
if _is_windows:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
else:  # pragma: no cover - 仅用于非 Windows 下 import 不报错
    user32 = kernel32 = None
    _WNDENUMPROC = None


def combo_to_vks(keys) -> list[int]:
    """["ctrl","r"] -> [0x11, 0x52]；无法识别的按键直接忽略。"""
    out = []
    for k in keys or []:
        code = VK_CODES.get(str(k).strip().lower())
        if code:
            out.append(code)
    return out


def _force_foreground(hwnd: int) -> bool:
    """尽力把窗口切到前台，返回是否成功。"""
    if not _is_windows:
        return False
    try:
        fg = user32.GetForegroundWindow()
        if int(fg) == int(hwnd):
            return True
        cur_thread = kernel32.GetCurrentThreadId()
        fg_thread = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        tgt_thread = user32.GetWindowThreadProcessId(hwnd, None)
        attached = []
        for th in (fg_thread, tgt_thread):
            if th and th != cur_thread and th not in attached:
                if user32.AttachThreadInput(th, cur_thread, True):
                    attached.append(th)
        try:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.25)
        finally:
            for th in attached:
                try:
                    user32.AttachThreadInput(th, cur_thread, False)
                except Exception:
                    pass
        return int(user32.GetForegroundWindow()) == int(hwnd)
    except Exception as exc:
        log.debug("抢焦点失败 hwnd=%s：%s", hwnd, exc)
        return False


def _send_input(vks: list[int]) -> None:
    """向前台窗口发按键（按下→抬起）。"""
    for code in vks:
        user32.keybd_event(code, 0, 0, 0)
        time.sleep(0.03)
    for code in reversed(vks):
        user32.keybd_event(code, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.03)


def _post_combo(hwnd: int, vks: list[int]) -> bool:
    """直接向窗口（含子窗口）投递按键消息，无需焦点。"""
    if not _is_windows or not vks:
        return False
    targets = [hwnd]

    def _cb(child, _lp):
        targets.append(int(child))
        return True

    try:
        user32.EnumChildWindows(hwnd, _WNDENUMPROC(_cb), 0)
    except Exception:
        pass

    sent = False
    for w in targets[:24]:  # 子窗口太多时不必全发
        try:
            for code in vks:
                user32.PostMessageW(w, WM_KEYDOWN, code, 0)
            for code in reversed(vks):
                user32.PostMessageW(w, WM_KEYUP, code, 0xC0000001)
            sent = True
        except Exception:
            continue
    return sent


def refresh_window(hwnd: int, keys) -> tuple[bool, str]:
    """给指定窗口发刷新按键。返回 (是否成功, 方式说明)。"""
    vks = combo_to_vks(keys)
    if not hwnd or not vks:
        return False, "no-key"
    if _force_foreground(hwnd):
        try:
            _send_input(vks)
            return True, "foreground"
        except Exception as exc:
            log.debug("keybd_event 失败：%s", exc)
    if _post_combo(hwnd, vks):
        return True, "postmessage"
    return False, "failed"


def refresh_target(target: dict, keys, cfg: dict | None = None, finder=None) -> tuple[bool, str]:
    """找到目标对应的 VNC 窗口并发送刷新按键。

    finder: 可注入的窗口查找函数 (target) -> [(hwnd, pid, title), ...]，
            默认用 vnc_monitor.find_target_windows（延迟导入避免循环依赖）。
    """
    if finder is None:
        try:
            import vnc_monitor  # 延迟导入
            finder = vnc_monitor.find_target_windows
        except Exception as exc:
            log.warning("无法导入窗口查找函数：%s", exc)
            return False, "no-finder"
    try:
        hits = finder(target) or []
    except Exception as exc:
        log.warning("窗口查找失败：%s", exc)
        return False, "finder-error"
    if not hits:
        return False, "window-not-found"
    hwnd = int(hits[0][0])
    ok, method = refresh_window(hwnd, keys)
    log.info("向窗口 hwnd=%s 发送刷新按键 %s -> %s(%s)",
             hwnd, "+".join(str(k) for k in (keys or [])), "成功" if ok else "失败", method)
    return ok, method


# ---------------------------------------------------------------------------
# 滚轮交互（滑动测试）
# ---------------------------------------------------------------------------
def client_rect_screen(hwnd: int) -> tuple[int, int, int, int]:
    """返回 (客户区左上角屏幕x, y, 客户区宽, 客户区高)。"""
    rect = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(rect))
    pt = wintypes.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return pt.x, pt.y, rect.right - rect.left, rect.bottom - rect.top


def send_wheel_at(hwnd: int, remote_w: int, remote_h: int,
                  rx: float, ry: float, delta: int, notches: int = 4,
                  settle: float = 2.0) -> bool:
    """把滚轮事件发到 VNC 窗口客户区映射的远端坐标 (rx, ry)。

    VNC Viewer 会把本机光标位置按客户区比例映射到远端屏幕，
    所以先抢焦点、把光标移到对应比例位置，再连发 notches 格滚轮。
    delta<0 = 向下滚，delta>0 = 向上滚。
    """
    if not _is_windows or not hwnd:
        return False
    if not _force_foreground(hwnd):
        return False
    try:
        sx0, sy0, cw, ch = client_rect_screen(hwnd)
        if cw <= 0 or ch <= 0:
            return False
        sx = sx0 + int(float(rx) / max(1, remote_w) * cw)
        sy = sy0 + int(float(ry) / max(1, remote_h) * ch)
        user32.SetCursorPos(sx, sy)
        time.sleep(0.25)
        for _ in range(max(1, notches)):
            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, ctypes.c_long(delta), 0)
            time.sleep(0.2)
        time.sleep(settle)
        return True
    except Exception as exc:
        log.debug("滚轮发送失败 hwnd=%s：%s", hwnd, exc)
        return False


# ---------------------------------------------------------------------------
# 鼠标停放 / 定点点击
#
# 坐标系一律用「客户区比例」(0~1)：VNC Viewer 会把本机光标按客户区比例映射到远端，
# 所以不需要知道远端分辨率。rx=0.5, ry=0.5 就是画面正中。
#
# 用途：
#   * 巡检收尾停放光标（park_cursor）——避免光标停在右侧中央等「悬停热区」上，
#     触发远端页面的 hover 弹出层、也避免截图里留着鼠标；
#   * 登录页自愈（click_at）——门户类页面点一下画面正中即可恢复。
# ---------------------------------------------------------------------------
def move_pointer(hwnd: int, rx: float, ry: float, settle: float = 0.12) -> bool:
    """把光标移到客户区比例位置 (rx, ry)。返回是否成功。"""
    if not _is_windows or not hwnd:
        return False
    # 巡检收尾要连续切 20+ 个 VNC 窗口，SetForegroundWindow 偶发被 Windows
    # 前台锁定拒绝（日志里表现为一批「巡检收尾停放光标 -> 失败」）。
    # 重试一次能救回大部分偶发失败；仍失败才放弃，语义不变、不影响巡检。
    if not _force_foreground(hwnd):
        time.sleep(0.15)
        if not _force_foreground(hwnd):
            return False
    try:
        sx0, sy0, cw, ch = client_rect_screen(hwnd)
        if cw <= 0 or ch <= 0:
            return False
        sx = sx0 + int(min(1.0, max(0.0, float(rx))) * cw)
        sy = sy0 + int(min(1.0, max(0.0, float(ry))) * ch)
        user32.SetCursorPos(sx, sy)
        if settle:
            time.sleep(settle)
        return True
    except Exception as exc:
        log.debug("光标移动失败 hwnd=%s：%s", hwnd, exc)
        return False


def click_at(hwnd: int, rx: float = 0.5, ry: float = 0.5,
             settle: float = 0.4) -> bool:
    """把光标移到 (rx, ry) 后点一次鼠标左键（按下 + 抬起）。"""
    if not move_pointer(hwnd, rx, ry):
        return False
    if not _is_windows:
        return False
    try:
        user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.08)
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        if settle:
            time.sleep(settle)
        return True
    except Exception as exc:
        log.debug("鼠标点击失败 hwnd=%s：%s", hwnd, exc)
        return False


def park_cursor(hwnd: int, mode: str = "center",
                to_ratio=(0.5, 0.5), from_ratio=(0.94, 0.5),
                steps: int = 8, settle: float = 0.1) -> bool:
    """巡检收尾把光标停到画面正中。

    mode:
      * "center" —— 直接移到 to_ratio（默认画面正中）；
      * "sweep"  —— 先从 from_ratio（默认右侧中央）沿水平方向「划走」到 to_ratio，
                     沿途触发移动事件，可清掉远端页面的 hover 弹出层。

    返回是否成功（失败不影响巡检）。
    """
    if str(mode).lower() == "sweep":
        if not move_pointer(hwnd, float(from_ratio[0]), float(from_ratio[1]), settle=0.08):
            return False
        n = max(1, int(steps))
        x1, y1 = float(to_ratio[0]), float(to_ratio[1])
        x0, y0 = float(from_ratio[0]), float(from_ratio[1])
        for i in range(1, n + 1):
            t = i / float(n)
            if not move_pointer(hwnd, x0 + (x1 - x0) * t, y0 + (y1 - y0) * t,
                                settle=0.05 if i < n else settle):
                return False
        return True
    return move_pointer(hwnd, float(to_ratio[0]), float(to_ratio[1]), settle=settle)


def _target_hwnd(target: dict, finder=None):
    """找目标对应的 VNC 窗口句柄；找不到返回 (None, 原因)。"""
    if finder is None:
        try:
            import vnc_monitor  # 延迟导入，避免循环依赖
            finder = vnc_monitor.find_target_windows
        except Exception as exc:
            log.warning("无法导入窗口查找函数：%s", exc)
            return None, "no-finder"
    try:
        hits = finder(target) or []
    except Exception as exc:
        log.warning("窗口查找失败：%s", exc)
        return None, "finder-error"
    if not hits:
        return None, "window-not-found"
    return int(hits[0][0]), ""


def park_target(target: dict, cfg: dict | None = None, finder=None) -> tuple[bool, str]:
    """按 cfg["cursor"] 把光标停放到目标画面（巡检收尾用）。

    目标级覆盖：target["cursor"] 浅合并到全局 cfg["cursor"] 之上，
    用于「只对某几块屏特殊处理」。例如腾讯云控制台那几块屏的
    「全部云产品」悬停菜单会盖住 dashboard，收尾要移到画面右边中间并单击一下：

        "cursor": {"to_ratio": [0.94, 0.5], "click_after_park": true}
    """
    ccfg = dict((cfg or {}).get("cursor") or {})
    ccfg.update(target.get("cursor") or {})          # 目标级覆盖
    if not ccfg.get("park_after_inspect", True):
        return False, "disabled"
    hwnd, why = _target_hwnd(target, finder)
    if not hwnd:
        log.warning("光标停放跳过：%s", why)
        return False, why
    mode = str(ccfg.get("mode", "center"))
    to_ratio = tuple(ccfg.get("to_ratio") or (0.5, 0.5))
    from_ratio = tuple(ccfg.get("from_ratio") or (0.94, 0.5))
    settle = float(ccfg.get("settle", 0.1))
    ok = park_cursor(hwnd, mode=mode, to_ratio=to_ratio, from_ratio=from_ratio,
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
        if click_at(hwnd, rx, ry, settle=settle):
            clicked += 1
        time.sleep(0.25)
    if clicked and points:
        try:
            move_pointer(hwnd, float(points[-1][0]), float(points[-1][1]), settle=settle)
        except Exception:
            pass
    log.info("巡检收尾停放光标 hwnd=%s 模式=%s -> %s（%.0f%%,%.0f%%）%s",
             hwnd, mode, "成功" if ok else "失败",
             float(to_ratio[0]) * 100, float(to_ratio[1]) * 100,
             ("；已在 %d 个点单击（清悬浮菜单）" % clicked) if clicked else "")
    return ok, ("parked+click" if clicked else ("parked" if ok else "failed"))


def click_target(target: dict, cfg: dict | None = None, finder=None,
                 rx: float = 0.5, ry: float = 0.5) -> tuple[bool, str]:
    """把光标移到目标画面 (rx, ry)（默认正中）并点一次左键。"""
    hwnd, why = _target_hwnd(target, finder)
    if not hwnd:
        log.warning("点击画面跳过：%s", why)
        return False, why
    ok = click_at(hwnd, rx, ry)
    log.info("向画面点击 hwnd=%s（%.0f%%,%.0f%%）-> %s",
             hwnd, float(rx) * 100, float(ry) * 100, "成功" if ok else "失败")
    return ok, "clicked" if ok else "failed"
