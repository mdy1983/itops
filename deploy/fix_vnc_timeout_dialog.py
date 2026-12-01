#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
修复：展厅屏整机离线时 RealVNC 弹「Timed out waiting for a response from the computer」

根因（2026-11-11 实测）
----------------------
192.0.2.24（左侧-屏幕16 / ls16）整机离线：ping 100% 丢包、5900/5901 连接超时；
正常屏 151.9 的 5900 是 0.009s 返回 RFB 005.000。
旧逻辑不探端口直接启动 Viewer → RealVNC 弹超时模态框；而 Viewer 主窗口在会话
建立之前就已存在（标题带目标名），ensure_viewer 误判「已连接」→ -screenshot 空等
40s × 3 轮（约 3 分钟/轮），错误弹窗标题只有「RealVNC Viewer」、不含目标名，
close_target_viewers 按目标找窗口永远关不掉 → 弹窗留在桌面。

修复（vnc_monitor.py，4 处）
---------------------------
1. 新增 vnc_port_reachable()：启动 Viewer 前先 TCP 探测 VNC 端口。
   24 台目标实测 23 台通（18 台 ConnMethod=udp 也照样监听 TCP 5900），不会误杀。
2. 新增 dismiss_vnc_error_dialogs()：识别并自动点 OK / WM_CLOSE 关掉错误弹窗，
   不误伤 Identity Check（标题不同）和正常会话窗口（类名 vwr::CSurfaceWin）。
3. ensure_viewer：端口不通则清理残留窗口并快速失败，不启动 Viewer；连接等待
   期间一旦出现错误弹窗也快速失败，不再空等 30s。
4. close_target_viewers 顺带清理错误弹窗；capture_once 对「端口不可达/连接报错」
   这类确定性失败不再重试 3 次。

幂等：每条替换都做 count==1 校验，ast/py_compile + 落盘复读校验，先备份。
"""
from __future__ import annotations

import ast
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("VNCPATCH_ROOT") or Path(__file__).resolve().parent.parent)
SRC = ROOT / "vnc_monitor.py"

NEW_HELPERS = '''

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
'''

REPLACEMENTS = [
    (
        '''def find_window(title_substr: str) -> tuple[int, str] | None:
    """按标题子串查找可见顶层窗口，返回 (pid, title)。"""
    hits = find_windows(title_substr)
    return (hits[0][1], hits[0][2]) if hits else None
''',
        '''def find_window(title_substr: str) -> tuple[int, str] | None:
    """按标题子串查找可见顶层窗口，返回 (pid, title)。"""
    hits = find_windows(title_substr)
    return (hits[0][1], hits[0][2]) if hits else None
''' + NEW_HELPERS,
        "helpers",
    ),
    (
        '''def close_target_viewers(target: dict) -> int:
    """关闭该目标的所有 VNC 窗口，返回关闭数量。"""
    hits = find_target_windows(target)
    if not hits:
        return 0
''',
        '''def close_target_viewers(target: dict) -> int:
    """关闭该目标的所有 VNC 窗口，返回关闭数量。"""
    # 连接超时等错误弹窗标题只有「RealVNC Viewer」，不含目标名 / IP，
    # 按目标找窗口永远找不到；这里统一清掉，避免弹窗堆在桌面挡住抓图。
    dismiss_vnc_error_dialogs()
    hits = find_target_windows(target)
    if not hits:
        return 0
''',
        "close_target_viewers cleanup",
    ),
    (
        '''    exe = cfg["viewer_exe"]
    if not Path(exe).exists():
        raise RuntimeError(f"未找到 VNC Viewer：{exe}")

    hit = find_target_viewer(target)
''',
        '''    exe = cfg["viewer_exe"]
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
''',
        "ensure_viewer precheck",
    ),
    (
        '''        # 连接等待期间也要兜底：对话框可能在首帧渲染前后才弹出来
        auto_confirm_identity_checks(max_wait=1.0)
        hit = find_target_viewer(target)
''',
        '''        # 连接等待期间也要兜底：对话框可能在首帧渲染前后才弹出来
        auto_confirm_identity_checks(max_wait=1.0)
        if dismiss_vnc_error_dialogs():
            # 对端无响应 / 认证失败等错误框：立即关掉并快速失败，不再空等 30s
            close_target_viewers(target)
            raise RuntimeError(f"RealVNC 连接报错（错误弹窗已自动关闭）：{target.get('host')}")
        hit = find_target_viewer(target)
''',
        "ensure_viewer dialog guard",
    ),
    (
        '''        except Exception as exc:
            last_err = f"VNC 连接不可用：{exc}"
            close_target_viewers(target)
            time.sleep(2)
            continue
''',
        '''        except Exception as exc:
            last_err = f"VNC 连接不可用：{exc}"
            close_target_viewers(target)
            # 端口不可达 / 连接报错是确定性失败，重试 3 次只会重复弹窗 + 白等
            if "端口不可达" in str(exc) or "RealVNC 连接报错" in str(exc):
                raise RuntimeError(last_err)
            time.sleep(2)
            continue
''',
        "capture_once fast-fail",
    ),
]


def main() -> int:
    src = SRC.read_text(encoding="utf-8")
    if "def vnc_port_reachable(" in src:
        print("[SKIP] 补丁已应用（vnc_port_reachable 已存在）")
        return 0

    bak = ROOT / f"vnc_monitor.py.bak-vnctimeout-{int(time.time())}"
    shutil.copy2(SRC, bak)
    print(f"[BAK] {bak.name}")

    for old, new, label in REPLACEMENTS:
        cnt = src.count(old)
        if cnt != 1:
            raise RuntimeError(f"[ABORT] 锚点 '{label}' 命中 {cnt} 次（应为 1），文件未改动")
        src = src.replace(old, new, 1)
        print(f"[OK] {label}")

    ast.parse(src)
    SRC.write_text(src, encoding="utf-8", newline="\n")
    chk = SRC.read_text(encoding="utf-8")
    for key in ("def vnc_port_reachable(", "def dismiss_vnc_error_dialogs(",
                "目标 VNC 端口不可达", "RealVNC 连接报错", "端口不可达\" in str(exc)"):
        assert key in chk, f"落盘校验失败：{key}"
    print("[OK] ast + 落盘复读校验通过")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"[FAIL] {exc}")
        sys.exit(1)
