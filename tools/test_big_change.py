# -*- coding: utf-8 -*-
"""
test_big_change.py — 画面变化检测回归测试

不连 VNC、不发钉钉，纯合成图验证：
  1. 变化比例计算正确（同一帧=0%，改动 50% 像素≈50%）
  2. 阈值判定正确（<30% 不报，>30% 报 BIG_CHANGE）
  3. prev_gray 传递 / 首轮无对比 / 恢复场景跳过对比
  4. state 里 base64 快照的存取往返
"""
import base64
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import monitor_detect as detect

CFG = {
    "blank_std_threshold": 6.0,
    "blank_mean_dark_threshold": 25.0,
    "min_edge_density": 0.0035,
    "min_unique_colors": 120,
    "content_ratio_threshold": 0.35,
    "baseline_min_samples": 5,
    "run_ocr": False,          # 测试不跑 OCR，快
    "change_ratio_threshold": 0.30,
}


def make_frame(seed: int, base_color=(24, 28, 38)) -> Image.Image:
    """合成一张「正常内容」的监控画面：随机色块 + 线条。"""
    import random
    random.seed(seed)
    img = Image.new("RGB", (1024, 768), base_color)
    d = ImageDraw.Draw(img)
    for _ in range(120):
        x, y = random.randint(10, 900), random.randint(10, 700)
        d.rectangle([x, y, x + random.randint(10, 60), y + random.randint(4, 14)],
                    fill=(random.randint(40, 200), random.randint(80, 220), random.randint(60, 200)))
    for _ in range(20):
        y = random.randint(40, 720)
        d.line([20, y, 1000, y + random.randint(-30, 30)],
               fill=(random.randint(60, 200), 200, 120), width=2)
    d.text((30, 20), "Dashboard Overview", fill=(230, 230, 230), font=detect._load_font(36))
    return img


def metrics_gray(img: Image.Image) -> np.ndarray:
    return np.asarray(img.convert("L").resize((160, 90), Image.BILINEAR), dtype=np.uint8)


def main() -> int:
    passed = failed = 0

    def check(name: str, ok: bool, detail: str = ""):
        nonlocal passed, failed
        passed += ok
        failed += (not ok)
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))

    # ---- 1. 变化比例计算 ----
    a = make_frame(1)
    b = make_frame(1)  # 完全相同
    ga, gb = metrics_gray(a), metrics_gray(b)
    r0 = detect._diff_ratio(ga, gb)
    check("同一帧变化比例=0%", abs(r0) < 0.001, f"实际 {r0:.4f}")

    # 改动右半边（约 50% 像素）：基于同一帧 a 改
    c = a.copy()
    d2 = ImageDraw.Draw(c)
    d2.rectangle([512, 0, 1023, 767], fill=(10, 10, 10))
    gc = metrics_gray(c)
    r1 = detect._diff_ratio(ga, gc)
    check("改动一半像素≈50%", 0.35 < r1 < 0.65, f"实际 {r1:.4f}")

    # ---- 2. 阈值判定 ----
    # 低于阈值（20% 改动）：基于 a 改左 1/5
    low = a.copy()
    dl = ImageDraw.Draw(low)
    dl.rectangle([0, 0, 204, 767], fill=(10, 10, 10))
    res_low = detect.analyze_screen(low, 1, CFG, run_ocr=False, prev_gray=ga)
    check("20% 改动不告警", res_low.anomaly is None,
          f"实际 {res_low.anomaly}（ratio={res_low.metrics.get('change_ratio')}）")

    # 高于阈值（60% 改动）：基于 a 改上 3/5
    high = a.copy()
    dh = ImageDraw.Draw(high)
    dh.rectangle([0, 0, 1023, 460], fill=(10, 10, 10))
    res_high = detect.analyze_screen(high, 1, CFG, run_ocr=False, prev_gray=ga)
    check("60% 改动触发 BIG_CHANGE", res_high.anomaly == detect.BIG_CHANGE,
          f"实际 {res_high.anomaly}（ratio={res_high.metrics.get('change_ratio')}）")
    check("BIG_CHANGE metrics 含 change_ratio",
          "change_ratio" in res_high.metrics)

    # ---- 3. 首轮无 prev_gray 不对比 ----
    res_first = detect.analyze_screen(make_frame(5), 1, CFG, run_ocr=False, prev_gray=None)
    check("首轮（无 prev_gray）不判变化", res_first.anomaly is None
          and "change_ratio" not in res_first.metrics)

    # ---- 4. base64 快照往返 ----
    raw = base64.b64encode(ga.tobytes()).decode("ascii")
    back = np.frombuffer(base64.b64decode(raw), dtype=np.uint8).reshape(90, 160)
    check("base64 快照往返无损", np.array_equal(ga, back))

    # ---- 5. 黑屏 vs 变化：黑屏优先 ----
    black = Image.new("RGB", (1024, 768), (5, 5, 5))
    res_black = detect.analyze_screen(black, 1, CFG, run_ocr=False, prev_gray=ga)
    check("画面突变黑屏时报 NO_PAGE 而非 BIG_CHANGE",
          res_black.anomaly == detect.NO_PAGE, f"实际 {res_black.anomaly}")

    # ---- 6. metrics 剔除 ndarray 后可 JSON 序列化 ----
    import json
    safe = {k: v for k, v in res_high.metrics.items() if k not in ("gray_small", "prev_gray")}
    try:
        json.dumps(safe)
        check("safe_metrics 可 JSON 序列化", True)
    except Exception as exc:
        check("safe_metrics 可 JSON 序列化", False, str(exc))

    print("=" * 60)
    print(f"结果：{passed} 通过 / {failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
