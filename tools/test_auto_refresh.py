# -*- coding: utf-8 -*-
"""
test_auto_refresh.py — 白屏/崩溃「自动刷新再告警」回归测试

不连 VNC、不发钉钉：用合成的「白屏图 / 正常图」+ 假的刷新和重截函数，
验证 recover_anomalous_screens() 的判定与副作用：

  1. 白屏 + 刷新后正常  -> 不再算异常，标记 recovered，留档刷新前证据图
  2. 白屏 + 刷新后仍白  -> 保留异常，判定依据里注明「已刷新 N 次仍未恢复」
  3. 刷新键送不出去      -> 保留异常，且不谎称已刷新
  4. 非可恢复异常(登录页) -> 不做刷新
  5. 预算用尽           -> 跳过刷新
  6. screen_recover 按键映射 / 无效句柄
"""
import datetime as dt
import sys
from pathlib import Path

from PIL import Image, ImageDraw

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import monitor_detect as detect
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


def good_frame(seed: int = 1) -> Image.Image:
    """有内容的正常画面（色块 + 线条，避免被判空白/内容过少）。"""
    import random
    random.seed(seed)
    img = Image.new("RGB", (1024, 768), (24, 28, 38))
    d = ImageDraw.Draw(img)
    for _ in range(120):
        x, y = random.randint(10, 900), random.randint(10, 700)
        d.rectangle([x, y, x + random.randint(10, 60), y + random.randint(4, 14)],
                    fill=(random.randint(40, 200), random.randint(80, 220), random.randint(60, 200)))
    for _ in range(30):
        x1, y1 = random.randint(0, 1000), random.randint(0, 760)
        d.line([x1, y1, x1 + random.randint(20, 200), y1 + random.randint(-40, 40)],
               fill=(200, 200, 210), width=2)
    return img


def blank_frame() -> Image.Image:
    """白屏：纯白，标准差 0 -> 判 blank。"""
    return Image.new("RGB", (1024, 768), (252, 252, 252))


DET = {
    "blank_std_threshold": 6.0,
    "blank_mean_dark_threshold": 25.0,
    "min_edge_density": 0.0035,
    "min_unique_colors": 120,
    "content_ratio_threshold": 0.35,
    "baseline_min_samples": 5,
    "run_ocr": False,
    "change_ratio_threshold": 0.40,
}


def build_case(tmp: Path, first_img: Image.Image, name: str = "测试屏", idx: int = 1):
    """构造一个「单目标单屏」的 contexts / analyzed，并已分析出结果。"""
    shots = tmp / name
    shots.mkdir(parents=True, exist_ok=True)
    target = {"name": name, "slug": "t1", "host": "198.51.100.1", "screens": 1,
              "screen_width": 1024, "screen_height": 768}
    ctx = {"target": target, "name": name, "shots": shots, "screens": [first_img],
           "error": None, "full": first_img, "full_size": "1024x768",
           "screen_size": "1024x768"}
    res = detect.analyze_screen(first_img, idx, DET, baseline=None, run_ocr=False, prev_gray=None)
    setattr(res, "crop_image", first_img)
    analyzed = {(0, idx): res}
    return [ctx], analyzed, shots, target


def base_cfg(**over):
    cfg = {"auto_refresh": {
        "enabled": True, "kinds": ["blank", "crash", "no_page"],
        "max_attempts": 2, "wait_seconds": 0, "keys": [["f5"], ["ctrl", "r"]],
        "max_total_seconds": 180, "notify_recovered": False}}
    cfg["auto_refresh"].update(over)
    return cfg


def run(tmp: Path, cfg, contexts, analyzed, refresh_fn, recapture_fn):
    return vnc_monitor.recover_anomalous_screens(
        contexts, analyzed, cfg, DET, False, {}, 5, dt.datetime.now(),
        refresh_fn=refresh_fn, recapture_fn=recapture_fn, sleep_fn=lambda s: None)


def main() -> int:
    tmp = BASE / "logs" / "selftest"
    tmp.mkdir(parents=True, exist_ok=True)

    # ---- 1. 白屏 -> 刷新后正常：不再算异常 ----
    calls = {"n": 0}

    def recapture_fixed(target, cfg):
        calls["n"] += 1
        return good_frame(7)

    ctxs, analyzed, shots, target = build_case(tmp / "case1", blank_frame())
    check("前置：白屏被判为 blank",
          analyzed[(0, 1)].anomaly == detect.BLANK, f"实际 {analyzed[(0, 1)].anomaly}")
    stats = run(tmp / "case1", base_cfg(), ctxs, analyzed,
                lambda t, k, c: (True, "foreground"), recapture_fixed)
    check("刷新后恢复正常 -> 不再算异常", analyzed[(0, 1)].anomaly is None,
          f"实际 {analyzed[(0, 1)].anomaly}")
    info = (ctxs[0].get("auto_refresh") or {}).get(1) or {}
    check("标记为 recovered", info.get("result") == "recovered", f"实际 {info.get('result')}")
    check("记录了刷新方式与次数",
          info.get("method") == "foreground" and info.get("attempts") == 1,
          f"实际 {info.get('method')}/{info.get('attempts')}")
    check("刷新前证据图已留档",
          bool(info.get("evidence")) and (shots / info["evidence"]).exists(),
          f"实际 {info.get('evidence')}")
    check("重截只调用了一次（恢复即停）", calls["n"] == 1, f"实际 {calls['n']}")
    check("ctx.screens 已换成刷新后画面", ctxs[0]["screens"][0].size == (1024, 768))

    # ---- 2. 白屏 -> 刷新后仍白：保留异常 + 注明已刷新 ----
    def recapture_still_blank(target, cfg):
        return blank_frame()

    ctxs, analyzed, shots, target = build_case(tmp / "case2", blank_frame())
    calls2 = {"n": 0}

    def recapture_count(target, cfg):
        calls2["n"] += 1
        return blank_frame()

    stats = run(tmp / "case2", base_cfg(), ctxs, analyzed,
                lambda t, k, c: (True, "postmessage"), recapture_count)
    check("刷新后仍白 -> 保留 blank 异常", analyzed[(0, 1)].anomaly == detect.BLANK,
          f"实际 {analyzed[(0, 1)].anomaly}")
    detail = analyzed[(0, 1)].detail or ""
    check("判定依据注明已刷新 2 次仍未恢复", "已自动刷新页面 2 次仍未恢复" in detail,
          f"实际 {detail[-40:]!r}")
    info2 = (ctxs[0].get("auto_refresh") or {}).get(1) or {}
    check("标记为 failed", info2.get("result") == "failed", f"实际 {info2.get('result')}")
    check("重试了 max_attempts 次", calls2["n"] == 2, f"实际 {calls2['n']}")

    # ---- 3. 刷新键送不出去：不谎称已刷新 ----
    ctxs, analyzed, shots, target = build_case(tmp / "case3", blank_frame())
    stats = run(tmp / "case3", base_cfg(), ctxs, analyzed,
                lambda t, k, c: (False, "window-not-found"), lambda t, c: good_frame(9))
    check("按键发送失败 -> 保留异常", analyzed[(0, 1)].anomaly == detect.BLANK,
          f"实际 {analyzed[(0, 1)].anomaly}")
    check("不谎称已刷新", "已自动刷新" not in (analyzed[(0, 1)].detail or ""),
          f"实际 {(analyzed[0, 1].detail or '')[-30:]!r}")
    check("未产生 auto_refresh 记录", not (ctxs[0].get("auto_refresh") or {}))
    check("失败时不产生「已恢复」统计",
          not any("恢复" in s for s in stats.get("测试屏", [])), f"实际 {stats}")

    # ---- 4. 非可恢复异常（登录页）不做刷新 ----
    def scan_img() -> Image.Image:
        img = good_frame(3)
        d = ImageDraw.Draw(img)
        d.rectangle([200, 300, 820, 470], fill=(250, 250, 250))
        d.text((240, 330), "username  password  密码  登录", fill=(10, 10, 10))
        d.text((240, 400), "忘記密碼   登 录", fill=(10, 10, 10))
        return img

    ctxs, analyzed, shots, target = build_case(tmp / "case4", good_frame(3))
    res = detect.analyze_screen(scan_img(), 1, DET, baseline=None, run_ocr=False, prev_gray=None)
    analyzed[(0, 1)] = res
    called = {"n": 0}

    def refresh_spy(t, k, c):
        called["n"] += 1
        return True, "foreground"

    # 用 OCR 关掉时登录页判不出来，这里直接伪造异常类型为 login 更稳妥
    analyzed[(0, 1)].anomaly = detect.LOGIN
    analyzed[(0, 1)].detail = "伪造的登录页"
    run(tmp / "case4", base_cfg(), ctxs, analyzed, refresh_spy, lambda t, c: good_frame(4))
    check("登录页（非 kinds）不触发刷新", called["n"] == 0, f"实际 {called['n']} 次")
    check("登录页异常保留", analyzed[(0, 1)].anomaly == detect.LOGIN)

    # ---- 5. 预算用尽 -> 跳过 ----
    ctxs, analyzed, shots, target = build_case(tmp / "case5", blank_frame())
    cfg5 = base_cfg(max_total_seconds=0)
    called5 = {"n": 0}

    def refresh_spy5(t, k, c):
        called5["n"] += 1
        return True, "foreground"

    stats5 = run(tmp / "case5", cfg5, ctxs, analyzed, refresh_spy5, lambda t, c: good_frame(5))
    check("预算用尽不刷新", called5["n"] == 0, f"实际 {called5['n']} 次")
    check("预算用尽时异常保留", analyzed[(0, 1)].anomaly == detect.BLANK)
    check("预算用尽有统计说明",
          any("预算用尽" in s for s in stats5.get("测试屏", [])), f"实际 {stats5}")

    # ---- 6. screen_recover 基础 ----
    check("按键映射 ctrl+r", screen_recover.combo_to_vks(["ctrl", "r"]) == [0x11, 0x52])
    check("按键映射 f5", screen_recover.combo_to_vks(["f5"]) == [0x74])
    check("未知按键被忽略", screen_recover.combo_to_vks(["f5", "不存在"]) == [0x74])
    ok, method = screen_recover.refresh_window(0, ["f5"])
    check("无效窗口返回失败", ok is False and method == "no-key", f"实际 {ok}/{method}")

    print("=" * 60)
    print(f"结果：{PASS} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
