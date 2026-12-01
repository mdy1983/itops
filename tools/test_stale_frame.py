# -*- coding: utf-8 -*-
"""test_stale_frame.py — 验证「最小化 VNC 窗口是否会导致截图帧冻结」。

做法：对「右侧6个屏」的第 3 屏（Zabbix Global view，带每分钟跳动的时钟）
在「最小化」和「还原」两种状态下各隔 70 秒截一次，比对像素是否变化。

结论含义：
  * 最小化状态两次相同、还原后不同  -> 确认最小化会冻结画面，必须改方案
  * 两种情况都不同                  -> 最小化不影响，问题在别处
"""
from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vnc_monitor as vm  # noqa: E402

SW, SH = 1920, 1080
SCREEN_INDEX = 3          # 第 3 屏（带时钟，最能反映是否刷新）
WAIT = 70


def grab(target, cfg) -> Image.Image:
    img = vm._legacy_capture_once(target, cfg)
    return img.crop(((SCREEN_INDEX - 1) * SW, 0, SCREEN_INDEX * SW, SH))


def sig(img: Image.Image):
    a = np.asarray(img.convert("L"), dtype=np.uint8)
    return (hashlib.md5(a.tobytes()).hexdigest()[:12],
            round(float(a.mean()), 2), round(float(a.std()), 2))


def main() -> int:
    cfg = vm.load_config()
    target = [t for t in cfg["targets"] if t.get("screens", 1) > 1][0]
    print(f"目标：{target['name']}  取第 {SCREEN_INDEX} 屏，间隔 {WAIT}s\n")

    # 强制关掉自动最小化，手工控制窗口状态
    cfg["minimize_viewer"] = False
    vm.close_target_viewers(target)
    vm.ensure_viewer(target, cfg, wait_seconds=30)

    # ---- 场景 A：最小化 ----
    vm.minimize_target_windows(target)
    time.sleep(4)
    a1 = sig(grab(target, cfg))
    print(f"[最小化] 第 1 次: {a1}")
    time.sleep(WAIT)
    a2 = sig(grab(target, cfg))
    print(f"[最小化] 第 2 次: {a2}   -> {'相同（画面冻结）' if a1[0] == a2[0] else '不同（仍在刷新）'}")

    # ---- 场景 B：还原窗口 ----
    for hwnd, _pid, _title in vm.find_target_windows(target):
        vm.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    time.sleep(4)
    b1 = sig(grab(target, cfg))
    print(f"\n[已还原] 第 1 次: {b1}")
    time.sleep(WAIT)
    b2 = sig(grab(target, cfg))
    print(f"[已还原] 第 2 次: {b2}   -> {'相同（仍冻结）' if b1[0] == b2[0] else '不同（正常刷新）'}")

    print("\n" + "=" * 62)
    if a1[0] == a2[0] and b1[0] != b2[0]:
        print("结论：❌ 最小化会让 VNC 停止推送画面 —— 必须取消「自动最小化」")
        rc = 1
    elif a1[0] != a2[0]:
        print("结论：✅ 最小化不影响刷新，问题不在最小化")
        rc = 0
    else:
        print("结论：⚠️ 两种状态都冻结 —— VNC 会话本身没有在刷新，需要重连")
        rc = 2
    print("=" * 62)

    vm.minimize_target_windows(target)
    del target
    return rc


if __name__ == "__main__":
    sys.exit(main())
