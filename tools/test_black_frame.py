# -*- coding: utf-8 -*-
"""「近黑帧」识别回归测试（2026-09-23）。

背景（用户报障：网页上屏幕3 一直在报异常）：
  展厅巡检迁到 161.200 后，本机（162.170）的计划任务忘了停，两边同时上报，
  而本机那条 VNC 会话早就断了、抓到的是**近黑帧**
  （mean≈25.2、std≈6.51、edge≈0.00224，1920x1080 全黑带一点压缩噪点）。
  这帧恰好跨不过「纯黑」判定门槛（要求 std<6 且 mean<25，两项都只差一点点），
  于是掉进第 5 条 low_content（相对历史基线）——而 low_content **不在**
  auto_refresh.kinds 里，所以既不会自动刷新、又一直报「画面信息量骤降」，
  网页上就成了「屏幕3 反复异常」。

修复：与第 3 条的「近白兜底」对称，补一条「近黑兜底」——
  std < blank_black_std_threshold(12) 且 mean < blank_black_mean_threshold(45)
  且 edge_density < min_edge_density(0.0035)  ⇒ 判 no_page（黑屏），
  这样才会走 auto_refresh 的 no_page 分支（F5 → Ctrl+R）。

覆盖：
  1. 真实近黑帧 fixture -> no_page，且 no_page 在 auto_refresh.kinds 里
  2. 合成近黑帧 -> no_page；纯黑 -> no_page（回归）
  3. 暗色但**有内容**的仪表盘 -> 不误判黑屏
  4. 深色稀疏页（灰底 + 几条线）-> 仍按基线判 low_content（不误吃成黑屏）
  5. 近白空屏 -> blank（对称回归）
  6. 开关关掉（阈值=0）-> 回到修复前行为（可回退）

不连 VNC、不发钉钉。
"""
import json
import sys
from pathlib import Path

from PIL import Image, ImageDraw

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import monitor_detect as detect  # noqa: E402

PASS, FAIL = 0, 0
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "vnc_black_frame.png"

DET = {
    "blank_std_threshold": 6.0,
    "blank_mean_dark_threshold": 25.0,
    "blank_black_std_threshold": 12.0,
    "blank_black_mean_threshold": 45.0,
    "blank_white_std_threshold": 12.0,
    "blank_white_mean_threshold": 235.0,
    "min_edge_density": 0.0035,
    "min_unique_colors": 120,
    "content_ratio_threshold": 0.35,
    "baseline_min_samples": 5,
    "change_ratio_threshold": 0.70,
    "run_ocr": False,
}


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("[PASS] %s" % name)
    else:
        FAIL += 1
        print("[FAIL] %s  %s" % (name, detail))


def near_black(w=1920, h=1080, base=25.0, sigma=8.0, block=32, specks=600, seed=3):
    """复刻真实近黑帧：整屏深灰 + 低频噪点 + 少量压缩斑点。

    关键点（踩过两次）：
      * 不能用 PIL 逐像素打点 —— std 只有 0.5，会落进「纯黑」分支，
        测不到本次新增的「近黑兜底」；
      * 也不能用逐像素高斯噪声 —— 高频噪声让 edge_density 飙到 0.11，
        直接变成「内容正常」；
      * 真实断流帧是「低频噪声（std≈6.5）+ 极稀疏斑点（edge≈0.002）」，
        即 VNC 编码后的近黑画面。下面按这个特征合成，指标与 fixture 基本一致。
    """
    import numpy as np
    rng = np.random.default_rng(seed)
    small = np.clip(rng.normal(base, sigma, (h // block, w // block)), 0, 255).astype("uint8")
    img = Image.fromarray(small).resize((w, h), Image.BICUBIC)
    d = ImageDraw.Draw(img)
    xs = rng.integers(2, w - 3, specks)
    ys = rng.integers(2, h - 3, specks)
    for x, y in zip(xs, ys):
        d.rectangle([int(x), int(y), int(x) + 1, int(y) + 1], fill=110)
    return img.convert("RGB")


def dark_dashboard(w=1920, h=1080):
    """暗色主题但有内容的大屏（真实暗色仪表盘不能被当成黑屏）。"""
    import random
    random.seed(7)
    img = Image.new("RGB", (w, h), (24, 28, 38))
    d = ImageDraw.Draw(img)
    for _ in range(900):
        x, y = random.randint(10, w - 80), random.randint(10, h - 40)
        d.rectangle([x, y, x + random.randint(20, 70), y + random.randint(6, 18)],
                    fill=(random.randint(60, 255), random.randint(90, 255), random.randint(90, 255)))
    for i in range(14):
        y = 40 + i * 70
        d.line([60, y, w - 120, y], fill=(120, 180, 240), width=3)
    return img


def main():
    print("=" * 60)
    print("近黑帧识别回归")
    print("=" * 60)

    # --- 1. 真实近黑帧 fixture ---
    if FIXTURE.exists():
        img = Image.open(FIXTURE).convert("RGB")
        m = detect.image_metrics(img)
        print("--- 1. 真实近黑帧 fixture ---")
        print("     metrics: mean=%s std=%s edge=%s colors=%s size=%s"
              % (m["mean"], m["std"], m["edge_density"], m["unique_colors"], img.size))
        r = detect.analyze_screen(img, 1, DET, baseline=0.04946, run_ocr=False, prev_gray=None)
        check("真实近黑帧判 no_page（黑屏）", r.anomaly == detect.NO_PAGE, "实际 %s" % r.anomaly)
        check("不再误判 low_content", r.anomaly != detect.LOW_CONTENT, "实际 %s" % r.anomaly)
        cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
        kinds = ((cfg.get("auto_refresh") or {}).get("kinds") or [])
        check("no_page 在 auto_refresh.kinds 里（会真的自动刷新）",
              detect.NO_PAGE in kinds, "kinds=%s" % kinds)
    else:
        check("真实近黑帧 fixture 存在", False, str(FIXTURE))

    # --- 2. 合成近黑 / 纯黑 ---
    print("--- 2. 合成近黑 / 纯黑 ---")
    syn = near_black()
    ms = detect.image_metrics(syn)
    print("     合成近黑 metrics: mean=%s std=%s edge=%s" % (ms["mean"], ms["std"], ms["edge_density"]))
    r = detect.analyze_screen(syn, 1, DET, baseline=0.049, run_ocr=False, prev_gray=None)
    check("合成近黑帧判 no_page", r.anomaly == detect.NO_PAGE, "实际 %s" % r.anomaly)
    r = detect.analyze_screen(Image.new("RGB", (1024, 768), (5, 5, 5)), 1, DET,
                              run_ocr=False, prev_gray=None)
    check("纯黑仍判 no_page（回归）", r.anomaly == detect.NO_PAGE, "实际 %s" % r.anomaly)

    # --- 3. 暗色有内容页不误判 ---
    print("--- 3. 暗色有内容页 ---")
    dash = dark_dashboard()
    md = detect.image_metrics(dash)
    print("     暗色仪表盘 metrics: mean=%s std=%s edge=%s" % (md["mean"], md["std"], md["edge_density"]))
    r = detect.analyze_screen(dash, 1, DET, baseline=0.06, run_ocr=False, prev_gray=None)
    check("暗色仪表盘不判黑屏", r.anomaly != detect.NO_PAGE, "实际 %s" % r.anomaly)

    # --- 4. 深色稀疏页仍走基线 low_content ---
    print("--- 4. 深色稀疏页（基线骤降） ---")
    sparse = Image.new("RGB", (1024, 768), (60, 62, 70))
    d = ImageDraw.Draw(sparse)
    for i in range(6):
        d.line([30, 60 + i * 110, 300, 60 + i * 110], fill=(225, 228, 235), width=3)
    msp = detect.image_metrics(sparse)
    print("     metrics: mean=%s std=%s edge=%s" % (msp["mean"], msp["std"], msp["edge_density"]))
    r = detect.analyze_screen(sparse, 1, DET, baseline=0.06, run_ocr=False, prev_gray=None)
    check("深色稀疏页仍判 low_content（未被吃成黑屏）",
          r.anomaly == detect.LOW_CONTENT, "实际 %s" % r.anomaly)

    # --- 5. 近白空屏对称回归 ---
    print("--- 5. 近白空屏（对称回归） ---")
    r = detect.analyze_screen(Image.new("RGB", (1024, 768), (252, 252, 252)), 1, DET,
                              run_ocr=False, prev_gray=None)
    check("纯白仍判 blank", r.anomaly == detect.BLANK, "实际 %s" % r.anomaly)

    # --- 6. 开关可回退 ---
    print("--- 6. 开关关掉 -> 回到修复前行为 ---")
    off = dict(DET)
    off["blank_black_std_threshold"] = 0.0
    r = detect.analyze_screen(near_black(), 1, off, baseline=0.049, run_ocr=False, prev_gray=None)
    check("关掉近黑兜底后恢复旧行为（low_content）",
          r.anomaly == detect.LOW_CONTENT, "实际 %s" % r.anomaly)

    print("=" * 60)
    print("结果：%d 通过 / %d 失败" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
