# -*- coding: utf-8 -*-
"""
test_login_click.py — 登录页「先点一下画面正中，恢复则不告警」回归测试

不连 VNC、不发钉钉：用合成的画面 + 假的点击/重截函数，验证
recover_login_screens() 的判定与副作用：

  1. 登录页 + 点击后正常  -> 不再算异常（**不发告警**），留档点击前证据图
  2. 登录页 + 点击后仍登录 -> 保留异常 + 注明「已点击 N 次仍未恢复」
  3. 点击送不出去          -> 保留异常，且不谎称已恢复
  4. click_kinds 为空      -> 完全不点击
  5. 白屏（blank）不走点击 -> 点击阶段只认 click_kinds，互不干扰
  6. 多屏目标只点异常那块屏的中心
  7. 收尾停放光标 park_target_cursor 的开关与异常兜底
"""
import datetime as dt
import sys
from pathlib import Path

from PIL import Image, ImageDraw

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import monitor_detect as detect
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
    import random
    random.seed(seed)
    img = Image.new("RGB", (1024, 768), (24, 28, 38))
    d = ImageDraw.Draw(img)
    for _ in range(120):
        x, y = random.randint(10, 900), random.randint(10, 700)
        d.rectangle([x, y, x + random.randint(10, 60), y + random.randint(4, 14)],
                    fill=(random.randint(40, 200), random.randint(80, 220), random.randint(60, 200)))
    return img


DET = {
    "blank_std_threshold": 6.0, "blank_mean_dark_threshold": 25.0,
    "min_edge_density": 0.0035, "min_unique_colors": 120,
    "content_ratio_threshold": 0.35, "baseline_min_samples": 5,
    "run_ocr": False, "change_ratio_threshold": 0.40,
}


def build_case(tmp: Path, count: int = 1, name: str = "测试屏"):
    """构造 contexts / analyzed，并把第 1 块屏伪造成登录页异常。"""
    shots = tmp / name
    shots.mkdir(parents=True, exist_ok=True)
    target = {"name": name, "slug": "t1", "host": "198.51.100.1", "screens": count,
              "screen_width": 1024, "screen_height": 768}
    frames = [good_frame(i + 1) for i in range(count)]
    ctx = {"target": target, "name": name, "shots": shots, "screens": frames,
           "error": None, "full": Image.new("RGB", (1024 * count, 768)),
           "full_size": f"{1024 * count}x768", "screen_size": "1024x768"}
    analyzed = {}
    for idx in range(1, count + 1):
        res = detect.ScreenResult(index=idx, anomaly=None, detail="")
        # 真实流程里分析器会把切好的画面挂上来（证据图靠它留档）
        setattr(res, "crop_image", frames[idx - 1])
        analyzed[(0, idx)] = res
    return [ctx], analyzed, shots, target


def base_cfg(**over):
    cfg = {"auto_refresh": {
        "enabled": True, "kinds": ["blank", "crash", "no_page"],
        "max_attempts": 2, "wait_seconds": 0, "keys": [["f5"], ["ctrl", "r"]],
        "max_total_seconds": 180, "notify_recovered": False,
        "click_kinds": ["login"], "click_attempts": 2, "click_wait_seconds": 0}}
    cfg["auto_refresh"].update(over)
    return cfg


def run(contexts, analyzed, cfg, click_fn, recapture_fn, patch=None):
    """patch: {-1: (anomaly, detail)} 复检时按屏号返回的结果覆盖。"""
    orig = detect.analyze_screen

    def fake_analyze(crop, index, cfg_, **kw):
        if patch and index in patch:
            anomaly, detail = patch[index]
            return detect.ScreenResult(index=index, anomaly=anomaly, detail=detail,
                                       metrics={}, text="")
        return detect.ScreenResult(index=index, anomaly=None, detail="", metrics={}, text="")

    detect.analyze_screen = fake_analyze
    try:
        return vnc_monitor.recover_login_screens(
            contexts, analyzed, cfg, DET, False, {}, 5, dt.datetime.now(),
            click_fn=click_fn, recapture_fn=recapture_fn, sleep_fn=lambda s: None)
    finally:
        detect.analyze_screen = orig


def main() -> int:
    tmp = BASE / "logs" / "selftest"
    tmp.mkdir(parents=True, exist_ok=True)

    # ---- 1. 登录页 -> 点击后正常：不再算异常（不发告警）----
    ctxs, analyzed, shots, target = build_case(tmp / "lc1")
    analyzed[(0, 1)].anomaly = detect.LOGIN
    analyzed[(0, 1)].detail = "识别到登录表单特征"
    clicks = {"n": 0, "pos": []}

    def click_ok(t, rx, ry):
        clicks["n"] += 1
        clicks["pos"].append((round(rx, 3), round(ry, 3)))
        return True, "clicked"

    stats = run(ctxs, analyzed, base_cfg(), click_ok, lambda t, c: good_frame(9))
    check("点击后正常 -> 不再算异常（不会进告警）", analyzed[(0, 1)].anomaly is None,
          f"实际 {analyzed[(0, 1)].anomaly}")
    info = (ctxs[0].get("auto_refresh") or {}).get(1) or {}
    check("标记为 recovered + action=click",
          info.get("result") == "recovered" and info.get("action") == "click",
          f"实际 {info.get('result')}/{info.get('action')}")
    check("点击前证据图已留档",
          bool(info.get("evidence")) and (shots / info["evidence"]).exists(),
          f"实际 {info.get('evidence')}")
    check("恢复即停（只点 1 次）", clicks["n"] == 1, f"实际 {clicks['n']}")
    check("点击位置=画面正中", clicks["pos"] == [(0.5, 0.5)], f"实际 {clicks['pos']}")
    check("统计里有「点击画面后恢复」",
          any("点击画面后恢复" in s for s in stats.get("测试屏", [])), f"实际 {stats}")

    # ---- 2. 登录页 -> 点击后仍登录：保留异常 + 注明已点击 ----
    ctxs, analyzed, shots, target = build_case(tmp / "lc2")
    analyzed[(0, 1)].anomaly = detect.LOGIN
    clicks2 = {"n": 0}

    def click_ok2(t, rx, ry):
        clicks2["n"] += 1
        return True, "clicked"

    stats2 = run(ctxs, analyzed, base_cfg(), click_ok2, lambda t, c: good_frame(11),
                 patch={1: (detect.LOGIN, "识别到登录表单特征")})
    check("点击后仍登录 -> 保留 login 异常", analyzed[(0, 1)].anomaly == detect.LOGIN,
          f"实际 {analyzed[(0, 1)].anomaly}")
    detail = analyzed[(0, 1)].detail or ""
    check("判定依据注明已点击 2 次仍未恢复",
          "已移动光标到画面正中点击 2 次仍未恢复" in detail, f"实际 {detail[-46:]!r}")
    info2 = (ctxs[0].get("auto_refresh") or {}).get(1) or {}
    check("标记为 failed", info2.get("result") == "failed", f"实际 {info2.get('result')}")
    check("重试了 click_attempts 次", clicks2["n"] == 2, f"实际 {clicks2['n']}")
    check("失败时不产生「已恢复」统计",
          not any("恢复" in s for s in stats2.get("测试屏", [])), f"实际 {stats2}")

    # ---- 3. 点击送不出去：不谎称已恢复 ----
    ctxs, analyzed, shots, target = build_case(tmp / "lc3")
    analyzed[(0, 1)].anomaly = detect.LOGIN
    stats3 = run(ctxs, analyzed, base_cfg(),
                 lambda t, rx, ry: (False, "window-not-found"),
                 lambda t, c: good_frame(13))
    check("点击失败 -> 保留异常", analyzed[(0, 1)].anomaly == detect.LOGIN,
          f"实际 {analyzed[(0, 1)].anomaly}")
    check("点击失败不产生「已恢复」记录", not (ctxs[0].get("auto_refresh") or {}),
          f"实际 {ctxs[0].get('auto_refresh')}")
    check("点击失败时异常依据不含「点击」说明",
          "点击" not in (analyzed[(0, 1)].detail or ""),
          f"实际 {(analyzed[0, 1].detail or '')[-30:]!r}")
    check("失败时不产生「已恢复」统计",
          not any("恢复" in s for s in stats3.get("测试屏", [])), f"实际 {stats3}")

    # ---- 4. click_kinds 为空 -> 完全不点击 ----
    ctxs, analyzed, shots, target = build_case(tmp / "lc4")
    analyzed[(0, 1)].anomaly = detect.LOGIN
    called4 = {"n": 0}

    def click_spy(t, rx, ry):
        called4["n"] += 1
        return True, "clicked"

    run(ctxs, analyzed, base_cfg(click_kinds=[]), click_spy, lambda t, c: good_frame(15))
    check("click_kinds 为空不点击", called4["n"] == 0, f"实际 {called4['n']}")
    check("click_kinds 为空时异常保留", analyzed[(0, 1)].anomaly == detect.LOGIN)

    # ---- 5. 白屏不走点击（阶段分工明确）----
    ctxs, analyzed, shots, target = build_case(tmp / "lc5")
    analyzed[(0, 1)].anomaly = detect.BLANK     # 白屏归阶段 2.5（刷新）处理
    called5 = {"n": 0}

    def click_spy5(t, rx, ry):
        called5["n"] += 1
        return True, "clicked"

    run(ctxs, analyzed, base_cfg(), click_spy5, lambda t, c: good_frame(17))
    check("白屏不触发点击自愈", called5["n"] == 0, f"实际 {called5['n']}")
    check("白屏异常保留（等 2.5 的刷新流程处理）", analyzed[(0, 1)].anomaly == detect.BLANK)

    # ---- 6. 多屏目标：只点异常那块屏的中心 ----
    ctxs, analyzed, shots, target = build_case(tmp / "lc6", count=2)
    analyzed[(0, 2)].anomaly = detect.LOGIN     # 第 2 块屏异常
    pos6 = []

    def click_spy6(t, rx, ry):
        pos6.append((round(rx, 3), round(ry, 3)))
        return True, "clicked"

    run(ctxs, analyzed, base_cfg(), click_spy6, lambda t, c: good_frame(19))
    check("只点异常那块屏（第 2 块）", pos6 == [(0.75, 0.5)], f"实际 {pos6}")

    # ---- 7. 收尾停放光标：开关与异常兜底 ----
    calls7 = {"n": 0}

    def park_ok(t, cfg):
        calls7["n"] += 1
        return True, "parked"

    ok, method = vnc_monitor.park_target_cursor({"name": "x"}, base_cfg(), park_fn=park_ok)
    check("停放光标默认开启并成功", ok is True and method == "parked", f"实际 {ok}/{method}")
    ok, method = vnc_monitor.park_target_cursor(
        {"name": "x"}, {"cursor": {"park_after_inspect": False}}, park_fn=park_ok)
    check("cursor.park_after_inspect=false 时跳过",
          ok is False and method == "disabled" and calls7["n"] == 1, f"实际 {ok}/{method}")

    def park_boom(t, cfg):
        raise RuntimeError("boom")

    ok, method = vnc_monitor.park_target_cursor({"name": "x"}, base_cfg(), park_fn=park_boom)
    check("停放异常不影响巡检（返回 exception）",
          ok is False and method == "exception", f"实际 {ok}/{method}")

    print("=" * 60)
    print(f"结果：{PASS} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
