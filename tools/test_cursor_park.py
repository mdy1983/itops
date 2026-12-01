# -*- coding: utf-8 -*-
"""
test_cursor_park.py — 鼠标停放 / 定点点击 回归测试

不连 VNC：把 Win32 的 user32 换成假的记录器，验证 screen_recover 里：

  1. move_pointer 按客户区比例映射坐标（0.5,0.5 = 正中）
  2. 比例越界自动夹到 [0,1]
  3. click_at 发出「按下 + 抬起」左键
  4. park_cursor(center) 最终停在画面正中
  5. park_cursor(sweep) 从右侧中央起、经 steps 步划回正中（末点=正中）
  6. park_target：找不到窗口 / 关闭开关 / 正常停放
  7. 非 Windows（_is_windows=False）时安全返回 False，不抛异常
"""
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import screen_recover

PASS, FAIL = 0, 0


def check(name: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"[PASS] {name} {extra}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {extra}")


class FakeUser32:
    """记录 SetCursorPos / mouse_event 调用。"""

    def __init__(self):
        self.positions = []
        self.events = []

    def SetCursorPos(self, x, y):
        self.positions.append((x, y))
        return 1

    def mouse_event(self, flags, dx, dy, data, extra):
        self.events.append(flags)
        return 0


CLIENT = (100, 200, 800, 600)      # 客户区左上角 (100,200)，宽 800 高 600


def install(monkey=None):
    fake = FakeUser32()
    screen_recover.user32 = fake
    screen_recover._is_windows = True
    screen_recover._force_foreground = lambda hwnd: True
    screen_recover.client_rect_screen = lambda hwnd: CLIENT
    return fake


def main() -> int:
    fake = install()

    # ---- 1. 比例映射 ----
    ok = screen_recover.move_pointer(1234, 0.5, 0.5, settle=0)
    check("move_pointer 成功", ok is True)
    check("正中 = 客户区中心 (500, 500)", fake.positions[-1] == (100 + 400, 200 + 300),
          f"实际 {fake.positions[-1]}")
    screen_recover.move_pointer(1234, 0.0, 1.0, settle=0)
    check("左下角 = (100, 800)", fake.positions[-1] == (100, 800), f"实际 {fake.positions[-1]}")

    # ---- 2. 越界夹取 ----
    screen_recover.move_pointer(1234, 2.5, -0.3, settle=0)
    check("越界比例被夹到 (1,0)", fake.positions[-1] == (900, 200), f"实际 {fake.positions[-1]}")

    # ---- 3. 点击事件 ----
    fake.events.clear()
    ok = screen_recover.click_at(1234, 0.5, 0.5, settle=0)
    check("click_at 成功", ok is True)
    check("发出 左键按下 + 左键抬起",
          fake.events == [screen_recover.MOUSEEVENTF_LEFTDOWN,
                          screen_recover.MOUSEEVENTF_LEFTUP],
          f"实际 {fake.events}")
    check("点击前先移动到目标位置", fake.positions[-1] == (500, 500), f"实际 {fake.positions[-1]}")

    # ---- 4. park_cursor(center) ----
    fake.positions.clear()
    ok = screen_recover.park_cursor(1234, mode="center", settle=0)
    check("center 模式成功", ok is True)
    check("center 模式只移动一次且落在正中",
          fake.positions == [(500, 500)], f"实际 {fake.positions}")

    # ---- 5. park_cursor(sweep)：从右侧中央划走 ----
    fake.positions.clear()
    ok = screen_recover.park_cursor(1234, mode="sweep", steps=4, settle=0)
    check("sweep 模式成功", ok is True)
    check("sweep 起点 = 右侧中央 (94%, 50%)",
          fake.positions[0] == (100 + int(0.94 * 800), 200 + 300),
          f"实际 {fake.positions[0]}")
    check("sweep 末点 = 画面正中 (500, 500)", fake.positions[-1] == (500, 500),
          f"实际 {fake.positions[-1]}")
    check("sweep 共移动 steps+1 次", len(fake.positions) == 5, f"实际 {len(fake.positions)}")
    check("sweep 水平推进（y 不变、x 递减）",
          all(p[1] == 500 for p in fake.positions) and
          all(fake.positions[i][0] > fake.positions[i + 1][0] for i in range(len(fake.positions) - 1)),
          f"实际 {fake.positions}")

    # ---- 6. park_target ----
    ok, method = screen_recover.park_target(
        {"name": "t"}, {"cursor": {"mode": "center"}}, finder=lambda t: [])
    check("找不到窗口 -> 跳过且不报错", ok is False and method == "window-not-found",
          f"实际 {ok}/{method}")

    ok, method = screen_recover.park_target(
        {"name": "t"}, {"cursor": {"park_after_inspect": False}},
        finder=lambda t: [(999, 1, "w")])
    check("park_after_inspect=false -> disabled", ok is False and method == "disabled",
          f"实际 {ok}/{method}")

    ok, method = screen_recover.park_target(
        {"name": "t"}, {"cursor": {"mode": "center", "settle": 0}},
        finder=lambda t: [(999, 1, "w")])
    check("正常停放 -> parked", ok is True and method == "parked", f"实际 {ok}/{method}")

    ok, method = screen_recover.click_target(
        {"name": "t"}, None, finder=lambda t: [(999, 1, "w")], rx=0.5, ry=0.5)
    check("click_target -> clicked", ok is True and method == "clicked", f"实际 {ok}/{method}")

    ok, method = screen_recover.click_target(
        {"name": "t"}, None, finder=lambda t: [])
    check("无窗口时点击安全跳过", ok is False and method == "window-not-found",
          f"实际 {ok}/{method}")

    # ---- 7. 非 Windows 环境安全降级 ----
    install()
    screen_recover._is_windows = False
    screen_recover.user32 = None
    check("非 Windows：move_pointer 返回 False",
          screen_recover.move_pointer(1, 0.5, 0.5) is False)
    check("非 Windows：click_at 返回 False",
          screen_recover.click_at(1, 0.5, 0.5) is False)
    check("非 Windows：park_cursor 返回 False",
          screen_recover.park_cursor(1, mode="center") is False)
    check("非 Windows：无效句柄 refresh 仍返回失败",
          screen_recover.refresh_window(0, ["f5"])[0] is False)

    print("=" * 60)
    print(f"结果：{PASS} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
