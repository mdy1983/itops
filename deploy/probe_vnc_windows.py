"""列出当前桌面所有可见顶层窗口，重点找 RealVNC 错误弹窗。"""
import ctypes
from ctypes import wintypes

u = ctypes.windll.user32
u.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u.IsWindowVisible.argtypes = [wintypes.HWND]

rows = []
CB = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

def cb(hwnd, _l):
    if not u.IsWindowVisible(hwnd):
        return True
    n = u.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return True
    buf = ctypes.create_unicode_buffer(n + 1)
    u.GetWindowTextW(hwnd, buf, n + 1)
    cls = ctypes.create_unicode_buffer(256)
    u.GetClassNameW(hwnd, cls, 256)
    pid = wintypes.DWORD()
    u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    rows.append((int(hwnd), pid.value, cls.value, buf.value))
    return True

u.EnumWindows(CB(cb), 0)

print("=== 全部可见窗口 ===")
for h, p, c, t in rows:
    print(f"HWND={h} PID={p} CLASS={c} TITLE={t}")
print("=== RealVNC 相关 ===")
for h, p, c, t in rows:
    if "VNC" in t or "VNC" in c or "RealVNC" in t:
        print(f"HWND={h} PID={p} CLASS={c} TITLE={t}")
