# -*- coding: utf-8 -*-
"""
test_scroll_check.py — 滑动测试（scroll_check）回归测试

离线 mock VNC 窗口 / 滚轮 / 截图，验证：
  1. scroll_test_due 的时间窗判定与幂等标记
  2. run_scroll_test 的 passed / recovered / failed / skipped 四条路径
  3. run_cycle 注入 SCROLL_STUCK 告警（monkeypatch 依赖，不连真机）

用法：
  python tools/test_scroll_check.py
"""
import sys
import datetime as dt
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import numpy as np
from PIL import Image

import vnc_monitor
import monitor_detect as detect

PASS, FAIL = 0, 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {extra}")


def make_img(seed: int = 0, size=(1920, 1080)) -> Image.Image:
    """生成一张大色块纹理图：不同 seed 亮度不同（保证降采样后 diff 明显）。"""
    base = 60 + (seed % 5) * 45  # 60/105/150/195/240 五档亮度
    rng = np.random.default_rng(seed)
    arr = np.full((size[1], size[0], 3), base, dtype=np.uint8)
    # 32px 大色块纹理（降采样后仍保留差异）
    for y in range(0, size[1], 32):
        for x in range(0, size[0], 32):
            v = base + int(rng.integers(-15, 15))
            arr[y:y+32, x:x+32] = v
    return Image.fromarray(arr)


# ---------------------------------------------------------------------------
# 1. scroll_test_due：时间窗与幂等
# ---------------------------------------------------------------------------
target = {
    "name": "t-scroll", "host": "203.0.113.4", "screens": 1,
    "scroll_check": {"times": ["09:30", "13:00"], "tolerance_minutes": 5},
}
state = {}

t1 = dt.datetime(2026, 9, 11, 9, 30)
check("due: 正点触发", vnc_monitor.scroll_test_due({}, target, state, t1) == "09:30")

t2 = dt.datetime(2026, 9, 11, 9, 33)
check("due: 容差内触发", vnc_monitor.scroll_test_due({}, target, state, t2) == "09:30")

t3 = dt.datetime(2026, 9, 11, 9, 40)
check("due: 超容差不触发", vnc_monitor.scroll_test_due({}, target, state, t3) is None)

state["scroll_test_done"] = {"2026-09-11 09:30": True}
check("due: 幂等（已做过）", vnc_monitor.scroll_test_due({}, target, state, t1) is None)

t4 = dt.datetime(2026, 9, 11, 13, 1)
check("due: 第二个时间点触发", vnc_monitor.scroll_test_due({}, target, state, t4) == "13:00")

state2 = {}
t5 = dt.datetime(2026, 9, 12, 9, 30)
check("due: 次日重新触发", vnc_monitor.scroll_test_due({}, target, state2, t5) == "09:30")

no_scroll_target = {"name": "t-plain", "host": "203.0.113.5", "screens": 1}
check("due: 未配置 scroll_check 不触发",
      vnc_monitor.scroll_test_due({}, no_scroll_target, {}, t1) is None)

# ---------------------------------------------------------------------------
# 2. run_scroll_test：四条路径
# ---------------------------------------------------------------------------
CFG = {"auto_refresh": {"keys": [["f5"], ["ctrl", "r"]]}}


def run_test(first_responds=True, second_responds=True,
             wheel_ok=True, window_found=True, refresh_ok=True):
    """构造 mock 环境跑一次 run_scroll_test。

    first_responds / second_responds: 第一次 probe（及刷新后重测的第二次 probe）
    中滚轮是否让画面变化。fake_refresh 后自动切到 second_responds。
    """
    calls = {"wheel": 0, "capture": 0, "refresh": 0}
    flags = {"respond": first_responds, "next": second_responds}
    state = {"cur": 0}

    def fake_windows(tgt):
        return [(111, 222, "title")] if window_found else []

    def fake_wheel(hwnd, rw, rh, rx, ry, delta, notches, settle):
        calls["wheel"] += 1
        if not wheel_ok:
            return False
        if flags["respond"]:
            state["cur"] += 1 if delta < 0 else -1
        return True

    def fake_capture(tgt, cfg):
        calls["capture"] += 1
        return make_img(state["cur"])

    def fake_refresh(tgt, keys, cfg):
        calls["refresh"] += 1
        if refresh_ok:
            flags["respond"] = flags["next"]  # 刷新后切换响应开关
        return (True, "mock") if refresh_ok else (False, "nope")

    orig = (vnc_monitor.find_target_windows,)
    vnc_monitor.find_target_windows = fake_windows
    try:
        res = vnc_monitor.run_scroll_test(
            target, CFG, dt.datetime(2026, 9, 11, 9, 30),
            shots_dir=None, capture_fn=fake_capture,
            wheel_fn=fake_wheel, refresh_fn=fake_refresh,
            sleep_fn=lambda s: None,
        )
    finally:
        vnc_monitor.find_target_windows = orig[0]
    return res, calls


res, calls = run_test(first_responds=True)
check("路径 passed: 结果", res["result"] == "passed", f"got {res}")
check("路径 passed: ratio 记录", res.get("ratio") is not None)
check("路径 passed: 不刷新", calls["refresh"] == 0)

res, calls = run_test(first_responds=False, second_responds=True)
check("路径 recovered: 结果", res["result"] == "recovered", f"got {res}")
check("路径 recovered: 刷新过一次", calls["refresh"] == 1)

res, calls = run_test(first_responds=False, second_responds=False)
check("路径 failed: 结果", res["result"] == "failed", f"got {res}")
check("路径 failed: detail 含已刷新", "已自动刷新" in res["detail"], res["detail"])

res, calls = run_test(window_found=False)
check("路径 skipped(无窗口): 结果", res["result"] == "skipped")
check("路径 skipped(无窗口): 不算异常", "未找到" in res["detail"])

res, calls = run_test(wheel_ok=False)
check("路径 skipped(滚轮失败): 结果", res["result"] == "skipped", f"got {res}")
check("路径 skipped(滚轮失败): 不触发刷新", calls["refresh"] == 0)

res, calls = run_test(first_responds=False, second_responds=False, refresh_ok=False)
check("路径 failed(刷新发送失败): 结果", res["result"] == "failed")
check("路径 failed(刷新发送失败): detail 提示", "刷新发送失败" in res["detail"])

# ---------------------------------------------------------------------------
# 3. 阈值边界（min_change_ratio 默认 0.015）
# ---------------------------------------------------------------------------
# mock 场景中"下滚"会切换到另一张亮度档不同的图（变化 100%），"不响应"则画面不变（0%）
res, _ = run_test(first_responds=True)
check("边界: 变化远超阈值判通过", res["result"] == "passed", f"got {res}")


# ---------------------------------------------------------------------------
# 4. SCROLL_STUCK 注入 run_cycle（monkeypatch 大部分依赖）
# ---------------------------------------------------------------------------
def test_cycle_injects_scroll_alert(monkey_window=True):
    """验证 failed 结果会作为 SCROLL_STUCK 走告警链路。"""
    scroll_target = dict(target)
    scroll_target["detection"] = {}

    captured_alerts = []

    def fake_capture(tgt, cfg):
        return make_img(7)

    def fake_analyze(image, index, cfg, **kw):
        return detect.ScreenResult(index=index, metrics={"mean": 100, "std": 50,
                                                         "edge_density": 0.01,
                                                         "unique_colors": 500,
                                                         "size": image.size},
                                   text="")

    def fake_send_alert(tgt, anomalies, cfg, state, now, shots_dir=None, trigger=""):
        captured_alerts.append([(a.kind, a.screen_index) for a in anomalies])
        return True

    def fake_scroll(tgt, cfg, now, shots_dir=None, capture_fn=None):
        return {"time": "09:30", "scheduled": "09:30", "result": "failed",
                "ratio": 0.001, "detail": "滚轮无响应，已自动刷新", "evidence": ""}

    def fake_scroll_tests(contexts, cfg, state, now, capture_fn=None, scroll_fn=None):
        for ctx in contexts:
            if ctx["target"].get("scroll_check"):
                ctx["scroll_test"] = fake_scroll(ctx["target"], cfg, now, ctx["shots"])
        return {ctx["name"]: ctx["scroll_test"] for ctx in contexts
                if ctx.get("scroll_test")}

    saved = {
        "capture_once": vnc_monitor.capture_once,
        "analyze": detect.analyze_screen,
        "send_alert": vnc_monitor.send_alert,
        "run_scroll_tests": vnc_monitor.run_scroll_tests,
        "within_window": vnc_monitor.within_window,
        "ensure_report_server": vnc_monitor.ensure_report_server,
        "rebuild_index": reporting_rebuild(),
    }
    cfg = {
        "schedule": {"days": [1, 2, 3, 4, 5, 6], "start": "09:00", "end": "20:00"},
        "detection": {"run_ocr": False, "workers": 1, "change_alert": False},
        "auto_refresh": {"enabled": False},
        "alert": {"cooldown_minutes": 0, "notify_recovery": False},
        "targets": [scroll_target],
    }
    state = {}
    vnc_monitor.capture_once = fake_capture
    detect.analyze_screen = fake_analyze
    vnc_monitor.send_alert = fake_send_alert
    vnc_monitor.run_scroll_tests = fake_scroll_tests
    vnc_monitor.within_window = lambda c, n=None: True
    vnc_monitor.ensure_report_server = lambda c: None
    try:
        outcomes = vnc_monitor._run_cycle_inner(cfg, state, now=dt.datetime(2026, 9, 11, 9, 30),
                                                force=True, trigger="测试")
    finally:
        vnc_monitor.capture_once = saved["capture_once"]
        detect.analyze_screen = saved["analyze"]
        vnc_monitor.send_alert = saved["send_alert"]
        vnc_monitor.run_scroll_tests = saved["run_scroll_tests"]
        vnc_monitor.within_window = saved["within_window"]
        vnc_monitor.ensure_report_server = saved["ensure_report_server"]
    return outcomes, captured_alerts


def reporting_rebuild():
    import report as r
    return r.rebuild_index


# 幂等标记直接调 run_scroll_tests 验证
state = {}
ctxs = [{"target": target, "name": "t-scroll", "shots": BASE / "shots" / "_test_scroll",
         "screens": [make_img(1)], "error": None, "full": make_img(1)}]
ctxs[0]["shots"].mkdir(parents=True, exist_ok=True)


outcomes, alerts = test_cycle_injects_scroll_alert()
check("run_cycle: 目标数", len(outcomes) == 1)
kinds = [k for k, _ in (alerts[0] if alerts else [])]
check("run_cycle: SCROLL_STUCK 已注入告警", detect.SCROLL_STUCK in kinds, f"got {alerts}")


def fake_scroll_ok(tgt, cfg, now, shots_dir=None, capture_fn=None):
    return {"time": now.strftime("%H:%M"), "scheduled": "09:30", "result": "passed",
            "ratio": 0.05, "detail": "ok", "evidence": ""}


res_map = vnc_monitor.run_scroll_tests(ctxs, CFG, state, dt.datetime(2026, 9, 11, 9, 30),
                                       scroll_fn=fake_scroll_ok)
check("run_scroll_tests: 返回结果", res_map.get("t-scroll", {}).get("result") == "passed")
check("run_scroll_tests: ctx 记录", ctxs[0].get("scroll_test", {}).get("result") == "passed")
check("run_scroll_tests: 幂等标记写入", state.get("scroll_test_done", {}).get("2026-09-11 09:30") is True)

# 已标记后不再触发
due = vnc_monitor.scroll_test_due(CFG, target, state, dt.datetime(2026, 9, 11, 9, 32))
check("run_scroll_tests: 标记后不再触发", due is None)


print()
print("=" * 60)
print(f"滑动测试回归：{PASS} 通过 / {FAIL} 失败")
sys.exit(0 if FAIL == 0 else 1)
