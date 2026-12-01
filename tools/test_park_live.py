# -*- coding: utf-8 -*-
"""
test_park_live.py — 实机验证：巡检收尾停放光标 + 登录页「点一下画面正中」

会真实操作本机的 VNC 窗口（移动本机光标、向远端画面点一次左键），因此：
  * 只对 --target 指定的一个目标做（默认取第一个能打开窗口的目标）
  * 点击前后各截一张图对比，确认「点一下」不会把画面点坏
  * 点击落在画面正中（0.5, 0.5），与登录页自愈行为一致

用法：
  python tools/test_park_live.py                 # 自动挑一个可用目标
  python tools/test_park_live.py --target ls9     # 指定 slug
  python tools/test_park_live.py --no-click       # 只验证停放光标，不点击
"""
import argparse
import ctypes
import sys
import time
from ctypes import wintypes
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from PIL import Image, ImageChops

import screen_recover
import vnc_monitor

PASS, FAIL = 0, 0


def check(name: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"[PASS] {name} {extra}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {extra}")


def cursor_pos():
    pt = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return (pt.x, pt.y)


def diff_ratio(a: Image.Image, b: Image.Image) -> float:
    if a.size != b.size:
        b = b.resize(a.size)
    ga = a.convert("L").resize((160, 90))
    gb = b.convert("L").resize((160, 90))
    d = ImageChops.difference(ga, gb)
    px = list(d.getdata())
    return sum(1 for v in px if v > 8) / float(len(px))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", default="")
    ap.add_argument("--no-click", action="store_true")
    args = ap.parse_args()

    cfg = vnc_monitor.load_config()
    targets = [t for t in cfg.get("targets", []) if t.get("enabled", True)]
    if args.target:
        targets = [t for t in targets if t.get("slug") == args.target]
    if not targets:
        print("没有匹配的目标")
        return 1

    # 找一个当前能拿到窗口的目标
    target = None
    for t in targets:
        hits = vnc_monitor.find_target_windows(t)
        if hits:
            target = t
            print(f"选中目标：{t.get('slug')} / {t.get('name')} host={t.get('host')} "
                  f"窗口数={len(hits)}")
            break
    if target is None:
        print("没有可用的 VNC 窗口（巡检窗口未打开？）")
        return 1

    hwnd, pid, title = vnc_monitor.find_target_windows(target)[0]
    sx, sy, cw, ch = screen_recover.client_rect_screen(hwnd)
    center = (sx + cw // 2, sy + ch // 2)
    print(f"窗口 hwnd={hwnd} 客户区=({sx},{sy}) {cw}x{ch} 期望正中={center}")

    # 先把光标挪到左上角，便于确认「停放」真的动了
    screen_recover.user32.SetCursorPos(sx + 5, sy + 5)
    time.sleep(0.3)
    before = cursor_pos()

    t0 = time.time()
    ok, method = vnc_monitor.park_target_cursor(target, cfg)
    dt_ms = (time.time() - t0) * 1000
    after = cursor_pos()
    check("停放光标调用成功", ok and method == "parked", f"实际 {ok}/{method}")
    check("光标已移动", after != before, f"{before} -> {after}")
    check("光标落在画面正中（±3px）",
          abs(after[0] - center[0]) <= 3 and abs(after[1] - center[1]) <= 3,
          f"实际 {after}，期望 {center}")
    print(f"  停放耗时 {dt_ms:.0f} ms（模式 {cfg.get('cursor', {}).get('mode')}）")

    # 停放后画面应当仍然是正常页面（截图能拿到、不是纯色空白）
    try:
        img1 = vnc_monitor.capture_once(target, cfg)
        img1.save(BASE / "logs" / "_park_after.png")
        m = vnc_monitor.detect.image_metrics(img1.convert("RGB"))
        check("停放后画面仍可截图", img1.size[0] > 0 and img1.size[1] > 0, f"{img1.size}")
        check("画面不是纯色空白", m["std"] > 6 or m["unique_colors"] > 120,
              f"std={m['std']} colors={m['unique_colors']}")
    except Exception as exc:
        check("停放后画面仍可截图", False, f"异常 {exc}")
        img1 = None

    # 点击（登录页自愈动作）
    if not args.no_click and img1 is not None:
        t0 = time.time()
        ok, method = screen_recover.click_target(target, cfg, finder=vnc_monitor.find_target_windows,
                                                 rx=0.5, ry=0.5)
        dt_ms = (time.time() - t0) * 1000
        check("点击画面调用成功", ok and method == "clicked", f"实际 {ok}/{method}")
        after_click = cursor_pos()
        check("点击后光标仍在画面正中",
              abs(after_click[0] - center[0]) <= 3 and abs(after_click[1] - center[1]) <= 3,
              f"实际 {after_click}")
        time.sleep(6)
        try:
            img2 = vnc_monitor.capture_once(target, cfg)
            img2.save(BASE / "logs" / "_click_after.png")
            ratio = diff_ratio(img1, img2)
            print(f"  点击耗时 {dt_ms:.0f} ms；点击前后画面差异 {ratio * 100:.2f}%")
            check("「点一下画面正中」不会点坏页面（差异 < 35%）", ratio < 0.35,
                  f"实际 {ratio * 100:.2f}%")
        except Exception as exc:
            check("点击后可重新截图", False, f"异常 {exc}")

        # 点击完再停放一次（真实流程里的收尾动作）
        ok2, _ = vnc_monitor.park_target_cursor(target, cfg)
        final = cursor_pos()
        check("再次停放仍落在画面正中",
              ok2 and abs(final[0] - center[0]) <= 3 and abs(final[1] - center[1]) <= 3,
              f"实际 {final}")

    # sweep 模式也实测一次（从右侧中央划走）
    cfg2 = dict(cfg)
    cfg2["cursor"] = dict(cfg.get("cursor") or {})
    cfg2["cursor"]["mode"] = "sweep"
    screen_recover.user32.SetCursorPos(sx + 5, sy + 5)
    time.sleep(0.25)
    ok, method = vnc_monitor.park_target_cursor(target, cfg2)
    final2 = cursor_pos()
    check("sweep 模式（从右侧中央划走）也落在画面正中",
          ok and abs(final2[0] - center[0]) <= 3 and abs(final2[1] - center[1]) <= 3,
          f"实际 {final2}，期望 {center}")

    print("=" * 60)
    print(f"结果：{PASS} 通过 / {FAIL} 失败")
    print("参考截图：logs/_park_after.png、logs/_click_after.png")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
