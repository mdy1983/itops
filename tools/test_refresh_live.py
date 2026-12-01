# -*- coding: utf-8 -*-
"""
test_refresh_live.py — 刷新按键实机验证

对指定目标真实发送一次 F5，对比刷新前后的画面签名：
如果该屏平时是静止的（连续多轮画面签名不变），刷新后签名改变
即可证明「按键确实送到了远端」。

用法：
    python tools/test_refresh_live.py            # 默认目标：左1下
    python tools/test_refresh_live.py 左1中
"""
import datetime as dt
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import monitor_detect as detect
import screen_recover
import vnc_monitor


def main() -> int:
    keyword = sys.argv[1] if len(sys.argv) > 1 else "左1下"
    cfg = vnc_monitor.load_config()

    target = None
    for t in cfg.get("targets", []):
        if keyword in t.get("name", "") or keyword in t.get("host", ""):
            target = t
            break
    if not target:
        print(f"未找到目标：{keyword}")
        return 2
    name = target.get("name")
    print(f"目标：{name}（{target.get('host')}）")

    # 巡检进行中就先等一等，避免与定时任务抢 VNC 窗口
    for _ in range(40):
        if not (vnc_monitor.DATA_DIR / "cycle.lock").exists():
            break
        time.sleep(5)
    else:
        print("巡检锁长时间未释放，退出")
        return 3

    print("刷新前截图 …")
    img1 = vnc_monitor.capture_once(target, cfg)
    sig1 = detect.frame_signature(img1)
    print(f"  签名1 = {sig1[:16]}…")

    ok, method = screen_recover.refresh_target(target, ["f5"], cfg, finder=vnc_monitor.find_target_windows)
    print(f"发送 F5 -> {'成功' if ok else '失败'}（方式 {method}）")
    if not ok:
        return 4

    print("等待 8s 后刷新后截图 …")
    time.sleep(8)
    img2 = vnc_monitor.capture_once(target, cfg)
    sig2 = detect.frame_signature(img2)
    print(f"  签名2 = {sig2[:16]}…")

    changed = sig1 != sig2
    ratio = detect._diff_ratio(
        __import__("numpy").asarray(img1.convert("L").resize((160, 90))),
        __import__("numpy").asarray(img2.convert("L").resize((160, 90))),
    )
    print(f"画面{'已变化 ✅（按键已送达远端）' if changed else '未变化 ⚠️（可能是静止内容，无法确证）'}，"
          f"像素变化比例 {ratio * 100:.1f}%")
    return 0 if changed else 1


if __name__ == "__main__":
    sys.exit(main())
