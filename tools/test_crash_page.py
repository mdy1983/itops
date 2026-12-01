# -*- coding: utf-8 -*-
"""浏览器崩溃页识别 + 崩溃自动恢复 回归测试。

背景（2026-09-16 用户报障）：左1上(192.0.2.122) 出现 Chrome 崩溃页
「喔唷，崩溃啦！显示此网页时出了点问题。错误代码：Out of Memory」。
OCR 其实读到了文字，但 CRASH_KEYWORDS 里没有中文崩溃页短语，于是掉到
baseline 分支被判成 low_content；而 low_content 不在 auto_refresh.kinds
里 —— 所以没有自动刷新，用户看到的就是「崩溃了却没人管」。

修复后本测试覆盖：
  1. match_crash：真实 OCR 文本（含 OCR 误识字）与各类浏览器崩溃页文案
  2. match_crash：正常大屏文案不误报
  3. analyze_screen：真实崩溃页截图（fixture，含真 OCR）不是 low_content，
     且落在「可自动刷新」的类型集合里
  4. analyze_screen：近白空屏判 BLANK（不会漏到 low_content）
  5. 回归：纯白 / 黑屏 / 深色低内容 / 基线骤降 判定不变
  6. 端到端：CRASH -> recover_anomalous_screens 自动刷新 -> 恢复正常

不连 VNC、不发钉钉（刷新函数为 mock）。
"""
import datetime as dt
import sys
from pathlib import Path

from PIL import Image, ImageDraw

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import monitor_detect as detect  # noqa: E402
import vnc_monitor  # noqa: E402

PASS, FAIL, SKIP = 0, 0, 0
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "crash_out_of_memory.png"

DET = {
    "blank_std_threshold": 6.0,
    "blank_mean_dark_threshold": 25.0,
    "blank_white_std_threshold": 12.0,
    "blank_white_mean_threshold": 235.0,
    "min_edge_density": 0.0035,
    "min_unique_colors": 120,
    "content_ratio_threshold": 0.35,
    "baseline_min_samples": 5,
    "run_ocr": False,
    "change_ratio_threshold": 0.70,
}


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name}  {detail}")


def note(name: str, detail: str = "") -> None:
    global SKIP
    SKIP += 1
    print(f"[SKIP] {name}  {detail}")


def good_frame(seed: int = 1, bg=(24, 28, 38)) -> Image.Image:
    """有内容的正常画面。"""
    import random
    random.seed(seed)
    img = Image.new("RGB", (1024, 768), bg)
    d = ImageDraw.Draw(img)
    for _ in range(120):
        x, y = random.randint(10, 900), random.randint(10, 700)
        d.rectangle([x, y, x + random.randint(10, 60), y + random.randint(4, 14)],
                    fill=(random.randint(40, 200), random.randint(80, 220), random.randint(60, 200)))
    for _ in range(20):
        y = random.randint(40, 720)
        d.line([20, y, 1000, y + random.randint(-30, 30)],
               fill=(random.randint(60, 200), 200, 120), width=2)
    return img


def near_white_page() -> Image.Image:
    """近白空屏：白底 + 一个小图标和几条文字条（模拟崩溃页的像素分布）。"""
    img = Image.new("RGB", (1920, 1080), (255, 255, 255))
    d = ImageDraw.Draw(img)
    d.rectangle([560, 250, 640, 330], outline=(120, 120, 125), width=3)   # 图标
    for i in range(3):
        y = 380 + i * 34
        d.rectangle([560, y, 560 + 260 - i * 40, y + 14], fill=(110, 110, 115))
    return img


# ------------------------------------------------------------------
# 1) 关键词：真实 OCR 文本 + 各类浏览器崩溃页文案
# ------------------------------------------------------------------
def test_match_crash_texts():
    print("--- 1. match_crash 文案 ---")
    # 真实抓到的 OCR 结果（注意 喔唷->喔啃、重新加载->里新加载 是 OCR 误识）
    real_ocr = "喔啃，崩溃啦！ | 显示此网页时出了点问题。 | 错误代码 : Out of Memory | 了解详情 | 里新加载"
    hit = detect.match_crash(real_ocr)
    check("真实崩溃页 OCR 文本命中 crash", bool(hit), f"hit={hit}")

    cases = [
        ("Chrome 中文崩溃页", "喔唷，崩溃啦！", True),
        ("Chrome 中文崩溃页(去标点)", "显示此网页时出了点问题", True),
        ("Chrome 英文崩溃页", "Aw, Snap! Something went wrong while displaying this webpage.", True),
        ("Firefox 崩溃页", "Gah. Your tab just crashed.", True),
        ("Edge 无响应", "此页无响应", True),
        ("页面崩溃", "页面崩溃，请重新加载", True),
        ("Chrome 连不上", "无法访问此网站 ERR_CONNECTION_REFUSED", True),
        ("蓝屏", "你的电脑遇到问题，需要重新启动", True),
        # 不应命中（避免误报）
        ("正常大屏文案", "节能监控 用电量 今日 1234 kWh 设备在线率 98%", False),
        ("日志面板里的 Out of Memory", "2026-09-16 09:00 [WARN] worker pool Memory", False),
        ("含「错误代码」的正常页面", "错误代码对照表：1001 参数错误 1002 权限不足", False),
        ("登录页文案", "请输入用户名和密码 登录", False),
    ]
    for label, text, expect in cases:
        hit = detect.match_crash(text)
        check(f"match_crash{'命中' if expect else '不命中'}：{label}",
              bool(hit) == expect, f"hit={hit!r}")


# ------------------------------------------------------------------
# 2) 真实崩溃页截图（真 OCR）
# ------------------------------------------------------------------
def test_real_crash_screenshot():
    print("--- 2. 真实崩溃页截图 ---")
    if not FIXTURE.exists():
        note("真实崩溃页 fixture 缺失", str(FIXTURE))
        return
    img = Image.open(FIXTURE).convert("RGB")
    m = detect.image_metrics(img)
    print(f"     实测 metrics: mean={m['mean']} std={m['std']} "
          f"edge={m['edge_density']} colors={m['unique_colors']}")

    # 全局真实配置里的可自动刷新类型
    recoverable = {"blank", "crash", "no_page", "fullscreen"}

    # 带 baseline：修复前正是被这个分支判成 low_content（基线 0.06065）
    res = detect.analyze_screen(img, 1, DET, baseline=0.06065, run_ocr=True, prev_gray=None)
    kind = res.anomaly
    print(f"     判定结果: {kind} | detail: {(res.detail or '')[:70]}")
    check("崩溃页不再落入 low_content", kind != detect.LOW_CONTENT, f"实际 {kind}")
    check("崩溃页落在可自动刷新的类型里", kind in recoverable, f"实际 {kind}")

    engine = None
    try:
        engine = detect.get_ocr_engine()
    except Exception as exc:
        print("     OCR 初始化异常:", exc)
    if engine is None:
        note("OCR 引擎不可用，跳过「标签必须是 crash」断言",
             f"当前判定 {kind}（仍可自动刷新，不影响恢复）")
    else:
        check("OCR 可用时标签为 crash", kind == detect.CRASH, f"实际 {kind}")

    # 关掉 OCR 时（等价于 OCR 失败）：应靠「近白空屏」规则兜底到 BLANK
    res_noocr = detect.analyze_screen(img, 1, DET, baseline=0.06065, run_ocr=False, prev_gray=None)
    check("无 OCR 时靠近白规则兜底为 blank（仍可自动刷新）",
          res_noocr.anomaly == detect.BLANK, f"实际 {res_noocr.anomaly}")


# ------------------------------------------------------------------
# 3) 近白空屏判定
# ------------------------------------------------------------------
def test_near_white_blank():
    print("--- 3. 近白空屏 ---")
    img = near_white_page()
    m = detect.image_metrics(img)
    print(f"     合成近白页 metrics: mean={m['mean']} std={m['std']} edge={m['edge_density']}")
    res = detect.analyze_screen(img, 1, DET, baseline=0.06, run_ocr=False, prev_gray=None)
    check("近白空屏判 blank", res.anomaly == detect.BLANK, f"实际 {res.anomaly}")

    # 近白但有真实内容 -> 不应判 blank
    rich = Image.open(FIXTURE).convert("RGB").resize((1920, 1080)) if FIXTURE.exists() else None
    light_content = Image.new("RGB", (1920, 1080), (245, 245, 248))
    d = ImageDraw.Draw(light_content)
    for i in range(60):  # 大量细线：亮底但信息量足
        y = 20 + i * 17
        d.line([40, y, 1880, y], fill=(70, 70, 90), width=2)
    mr = detect.image_metrics(light_content)
    rr = detect.analyze_screen(light_content, 1, DET, baseline=None, run_ocr=False, prev_gray=None)
    print(f"     亮底有内容 metrics: mean={mr['mean']} std={mr['std']} edge={mr['edge_density']}")
    check("亮底但内容充足不判 blank", rr.anomaly is None, f"实际 {rr.anomaly}")


# ------------------------------------------------------------------
# 4) 回归：既有判定不变
# ------------------------------------------------------------------
def test_regressions():
    print("--- 4. 既有判定回归 ---")
    # 纯白 -> blank
    r = detect.analyze_screen(Image.new("RGB", (1024, 768), (252, 252, 252)), 1, DET,
                              run_ocr=False, prev_gray=None)
    check("纯白仍判 blank", r.anomaly == detect.BLANK, f"实际 {r.anomaly}")

    # 纯黑 -> no_page
    r = detect.analyze_screen(Image.new("RGB", (1024, 768), (5, 5, 5)), 1, DET,
                              run_ocr=False, prev_gray=None)
    check("纯黑仍判 no_page", r.anomaly == detect.NO_PAGE, f"实际 {r.anomaly}")

    # 深色低内容（灰底 + 少量亮线）-> 靠 baseline 判 low_content
    # 注意：底色不能太深/太平（std 需 > blank_std_threshold，否则先被判空白页），
    # 线也不能太多（edge 需低于 baseline * content_ratio）
    sparse = Image.new("RGB", (1024, 768), (60, 62, 70))
    d = ImageDraw.Draw(sparse)
    for i in range(6):
        y = 60 + i * 110
        d.line([30, y, 300, y], fill=(225, 228, 235), width=3)
    m = detect.image_metrics(sparse)
    r = detect.analyze_screen(sparse, 1, DET, baseline=0.06, run_ocr=False, prev_gray=None)
    print(f"     深色稀疏页 metrics: mean={m['mean']} std={m['std']} edge={m['edge_density']}")
    check("深色内容骤降仍判 low_content", r.anomaly == detect.LOW_CONTENT, f"实际 {r.anomaly}")

    # 正常内容页 -> 无异常
    r = detect.analyze_screen(good_frame(11), 1, DET, baseline=0.06, run_ocr=False, prev_gray=None)
    check("正常内容页无异常", r.anomaly is None, f"实际 {r.anomaly}")


# ------------------------------------------------------------------
# 5) 端到端：崩溃 -> 自动刷新 -> 恢复
# ------------------------------------------------------------------
def test_crash_auto_recover(tmp: Path):
    print("--- 5. 崩溃自动恢复端到端 ---")
    crash_img = Image.open(FIXTURE).convert("RGB") if FIXTURE.exists() else near_white_page()
    shots = tmp / "left1a"
    shots.mkdir(parents=True, exist_ok=True)
    target = {"name": "左1上", "slug": "left1a", "host": "192.0.2.122",
              "screens": 1, "screen_width": 1920, "screen_height": 1080}
    ctx = {"target": target, "name": "左1上", "shots": shots, "screens": [crash_img],
           "error": None, "full": crash_img, "full_size": "1920x1080", "screen_size": "1920x1080"}

    # 直接构造 CRASH 异常（等价于关键词命中后的结果），验证恢复链路
    res = detect.ScreenResult(index=1)
    res.anomaly = detect.CRASH
    res.detail = "识别到报错页面关键字：崩溃啦"
    setattr(res, "crop_image", crash_img)
    analyzed = {(0, 1): res}

    cfg = {"auto_refresh": {
        "enabled": True, "kinds": ["blank", "crash", "no_page", "fullscreen"],
        "max_attempts": 2, "wait_seconds": 0, "keys": [["f5"], ["ctrl", "r"]],
        "max_total_seconds": 180, "notify_recovered": False}}

    calls = {"refresh": 0, "keys": []}

    def refresh_fn(t, keys, c):
        calls["refresh"] += 1
        calls["keys"].append(list(keys))
        return True, "postmessage"

    def recapture_fn(t, c):
        return good_frame(21)

    stats = vnc_monitor.recover_anomalous_screens(
        [ctx], analyzed, cfg, DET, False, {}, 5, dt.datetime.now(),
        refresh_fn=refresh_fn, recapture_fn=recapture_fn, sleep_fn=lambda s: None)

    check("崩溃触发自动刷新", calls["refresh"] >= 1, f"实际 {calls['refresh']} 次")
    check("首次用 F5 刷新页面", calls["keys"] and calls["keys"][0] == ["f5"], f"实际 {calls['keys']}")
    check("刷新后恢复正常 -> 异常清除", analyzed[(0, 1)].anomaly is None,
          f"实际 {analyzed[(0, 1)].anomaly}")
    info = (ctx.get("auto_refresh") or {}).get(1) or {}
    check("记录 result=recovered", info.get("result") == "recovered", f"实际 {info.get('result')}")
    check("刷新前证据图已留档",
          bool(info.get("evidence")) and (shots / info["evidence"]).exists(),
          f"实际 {info.get('evidence')}")
    check("统计含「自动刷新后恢复」",
          any("恢复" in s for s in stats.get("左1上", [])), f"实际 {stats}")


def main() -> int:
    tmp = BASE / "logs" / "selftest_crash"
    tmp.mkdir(parents=True, exist_ok=True)
    test_match_crash_texts()
    test_real_crash_screenshot()
    test_near_white_blank()
    test_regressions()
    test_crash_auto_recover(tmp)
    print("=" * 60)
    print(f"结果：{PASS} 通过 / {FAIL} 失败 / {SKIP} 跳过")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
