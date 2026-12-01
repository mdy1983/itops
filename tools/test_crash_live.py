# -*- coding: utf-8 -*-
"""test_crash_live.py — 崩溃页「自动刷新恢复」实机验证

对当前处于崩溃页的目标跑一遍真实链路（不依赖定时巡检）：

  1. 截图 + 真 OCR 分析 -> 判定结果必须是「可自动刷新」的类型（crash / blank）
     （修复前这里会是 low_content —— 正是没被自动刷新的原因）
  2. 发送 F5（等价于阶段 2.5 的自动刷新动作）
  3. 等 12s 复检 -> 正常则说明崩溃页确实能靠刷新恢复

用法：
    python tools/test_crash_live.py                    # 默认目标：左1上
    python tools/test_crash_live.py 192.0.2.122
"""
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import monitor_detect as detect  # noqa: E402
import screen_recover  # noqa: E402
import vnc_monitor  # noqa: E402


def main() -> int:
    keyword = sys.argv[1] if len(sys.argv) > 1 else "左1上"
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

    # 巡检进行中先等待，避免与定时任务抢 VNC 窗口
    for _ in range(40):
        if not (vnc_monitor.DATA_DIR / "cycle.lock").exists():
            break
        time.sleep(5)
    else:
        print("巡检锁长时间未释放，退出")
        return 3

    det_cfg = vnc_monitor._merged_detect_cfg(cfg.get("detection", {}), target)
    recoverable = set((cfg.get("auto_refresh") or {}).get("kinds") or [])

    print("① 截图 + 分析 …")
    img1 = vnc_monitor.capture_once(target, cfg)
    screens = detect.split_screens(img1, int(target.get("screens", 1)),
                                   (int(target.get("screen_width", 1920)),
                                    int(target.get("screen_height", 1080))))
    res1 = detect.analyze_screen(screens[0], 1, det_cfg, baseline=None, run_ocr=True, prev_gray=None)
    print(f"   判定 = {res1.anomaly} | {(res1.detail or '')[:80]}")
    if res1.text:
        print(f"   OCR = {res1.text[:150]!r}")
    print(f"   metrics: mean={res1.metrics['mean']} std={res1.metrics['std']} "
          f"edge={res1.metrics['edge_density']} colors={res1.metrics['unique_colors']}")

    if res1.anomaly is None:
        print("② 画面当前正常，无需恢复 —— 说明此前已被恢复或已人工处理")
        return 0

    if res1.anomaly not in recoverable:
        print(f"❌ 判定为「{res1.anomaly}」，不在 auto_refresh.kinds {sorted(recoverable)} 里，"
              f"不会自动刷新（需修检测/配置）")
        return 1
    print(f"✅ 判定为「{res1.anomaly}」，属于可自动刷新类型")

    print("② 发送 F5 刷新 …")
    ok, method = screen_recover.refresh_target(target, ["f5"], cfg,
                                               finder=vnc_monitor.find_target_windows)
    print(f"   发送结果：{'成功' if ok else '失败'}（方式 {method}）")
    if not ok:
        return 4

    print("③ 等 12s 后复检 …")
    time.sleep(12)
    img2 = vnc_monitor.capture_once(target, cfg)
    screens2 = detect.split_screens(img2, int(target.get("screens", 1)),
                                    (int(target.get("screen_width", 1920)),
                                     int(target.get("screen_height", 1080))))
    res2 = detect.analyze_screen(screens2[0], 1, det_cfg, baseline=None, run_ocr=True, prev_gray=None)
    print(f"   复检 = {res2.anomaly} | {(res2.detail or '')[:80]}")

    if res2.anomaly is None:
        print("✅ 刷新后已恢复正常 —— 崩溃页自动恢复链路验证通过")
        return 0
    print(f"⚠️ 刷新后仍为「{res2.anomaly}」（生产环境会再试 Ctrl+R，仍异常才告警）")
    return 5


if __name__ == "__main__":
    sys.exit(main())
