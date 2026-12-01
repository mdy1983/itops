# -*- coding: utf-8 -*-
"""目标级告警配置回归测试：

1. filter_alert_kinds：alert_kinds 白名单过滤
2. 目标级 detection.change_alert=false 关闭画面变化检测（phase2 prev_gray 逻辑）
3. 组合场景：rlogo 只对 blank/crash 告警，big_change 被抑制且不产生恢复

不连 VNC、不发钉钉，全部 mock。通过输出 PASS，失败退出码 1。
"""
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import vnc_monitor  # noqa: E402
import monitor_detect as detect  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = ""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name}  {detail}")


# ------------------------------------------------------------------
# 1) filter_alert_kinds
# ------------------------------------------------------------------
def test_filter_alert_kinds():
    print("--- filter_alert_kinds ---")
    a_blank = detect.Anomaly(1, detect.BLANK, "空白", None)
    a_crash = detect.Anomaly(1, detect.CRASH, "崩溃", None)
    a_big = detect.Anomaly(1, detect.BIG_CHANGE, "变化 55%", None)
    a_login = detect.Anomaly(1, detect.LOGIN, "登录页", None)

    tgt = {"name": "rlogo", "alert_kinds": ["blank", "crash"]}
    rep, skipped = vnc_monitor.filter_alert_kinds(tgt, [a_blank, a_crash, a_big, a_login])
    check("白名单内(blank/crash)保留", {a.kind for a in rep} == {"blank", "crash"},
          f"got {[a.kind for a in rep]}")
    check("白名单外(big_change/login)被忽略", skipped == {"big_change", "login"},
          f"got {skipped}")

    # 未配置白名单 -> 不过滤
    rep, skipped = vnc_monitor.filter_alert_kinds({"name": "x"}, [a_big, a_login])
    check("未配置白名单：不过滤", len(rep) == 2 and not skipped)

    # 空列表 -> 不过滤（视为未配置）
    rep, skipped = vnc_monitor.filter_alert_kinds({"name": "x", "alert_kinds": []}, [a_big])
    check("空白名单：不过滤", len(rep) == 1 and not skipped)

    # 全部被过滤 -> 空列表
    rep, skipped = vnc_monitor.filter_alert_kinds(tgt, [a_big])
    check("全部不在白名单：返回空", rep == [] and skipped == {"big_change"})

    # 空异常列表
    rep, skipped = vnc_monitor.filter_alert_kinds(tgt, [])
    check("空异常列表", rep == [] and not skipped)


# ------------------------------------------------------------------
# 2) 目标级 change_alert 开关（phase2 任务构建逻辑）
# ------------------------------------------------------------------
def test_target_change_alert_switch():
    print("--- 目标级 change_alert 开关 ---")
    import base64
    import numpy as np
    import tempfile
    from PIL import Image

    state = {"cooldowns": {}, "baselines": {}, "last_status": {}, "active_alerts": {}}
    # 全局 change_alert=True，rlogo 关闭
    detect_cfg = dict(vnc_monitor.DEFAULT_CONFIG["detection"])
    detect_cfg["change_alert"] = True

    # 造一个 rlogo 的 context：prev_gray_state 有上一轮快照
    gray = np.zeros((90, 160), dtype=np.uint8)
    state["prev_gray"] = {"rlogo#1": base64.b64encode(gray.tobytes()).decode("ascii")}

    rlogo = {"name": "rlogo", "slug": "rlogo", "host": "192.0.2.15",
             "screens": 1, "screen_width": 3840, "screen_height": 2160,
             "enabled": True,
             "detection": {"change_alert": False},
             "alert_kinds": ["blank", "crash"]}
    normal = {"name": "normal", "slug": "normal", "host": "203.0.113.4",
              "screens": 1, "screen_width": 1920, "screen_height": 1080,
              "enabled": True}

    ctx_r = {"target": rlogo, "name": "rlogo", "error": None,
             "screens": [Image.new("RGB", (1920, 1080), (40, 40, 40))]}
    ctx_n = {"target": normal, "name": "normal", "error": None,
             "screens": [Image.new("RGB", (1920, 1080), (40, 40, 40))]}

    # 直接验证 _merged_detect_cfg + 开关逻辑（复刻 phase2 内联代码）
    for label, ctx, expect_on in (("rlogo 变化检测关", ctx_r, False),
                                  ("normal 变化检测开", ctx_n, True)):
        this_cfg = vnc_monitor._merged_detect_cfg(detect_cfg, ctx["target"])
        change_alert_on = bool(detect_cfg.get("change_alert", True))
        tgt_change_on = change_alert_on and bool(this_cfg.get("change_alert", True))
        check(label, tgt_change_on == expect_on, f"tgt_change_on={tgt_change_on}")

    # 实测 prev_gray 传递：rlogo 的分析结果里不应有 change_ratio
    state["last_status"] = {"rlogo": {1: "OK"}}
    task_r = None
    # 复刻 phase2 构建逻辑
    prev_gray_state = state["prev_gray"]
    for ci, ctx in enumerate([ctx_r, ctx_n]):
        this_cfg = vnc_monitor._merged_detect_cfg(detect_cfg, ctx["target"])
        tgt_change_on = bool(detect_cfg.get("change_alert", True)) and \
            bool(this_cfg.get("change_alert", True))
        for idx, crop in enumerate(ctx["screens"], start=1):
            key = f"{ctx['name']}#{idx}"
            prev_gray = None
            if tgt_change_on:
                raw = prev_gray_state.get(key)
                if raw:
                    prev_gray = np.frombuffer(base64.b64decode(raw), dtype=np.uint8).reshape(90, 160)
            if ctx["name"] == "rlogo":
                check("rlogo 分析任务不带 prev_gray", prev_gray is None)
            else:
                # normal 无快照（key 不同），也是 None
                check("normal(无快照) prev_gray=None", prev_gray is None)


# ------------------------------------------------------------------
# 3) 组合场景：rlogo big_change 被抑制 + 恢复通知不泄露
# ------------------------------------------------------------------
def test_rlogo_end_to_end():
    print("--- rlogo 组合场景 ---")
    # handle_recovery 只对 active_alerts 里登记过的告警发恢复；
    # 被白名单过滤掉的 big_change 从未登记 -> 不产生恢复消息
    state = {"cooldowns": {}, "baselines": {}, "last_status": {}, "active_alerts": {}}
    now = dt.datetime(2026, 9, 14, 10, 0, 0)
    rlogo = {"name": "rlogo", "alert_kinds": ["blank", "crash"]}
    a_big = detect.Anomaly(1, detect.BIG_CHANGE, "变化 55%", None)
    a_blank = detect.Anomaly(1, detect.BLANK, "空白", None)

    # 模拟一轮：big_change + blank 同时检出
    reportable, skipped = vnc_monitor.filter_alert_kinds(rlogo, [a_big, a_blank])
    check("组合场景：只有 blank 会告警",
          [a.kind for a in reportable] == ["blank"] and skipped == {"big_change"})

    # 只有 blank 登记 active_alerts；下一轮恢复时只处理 blank
    vnc_monitor._register_active_alerts(state, "rlogo", reportable, now)
    check("active_alerts 只登记 blank",
          set(state["active_alerts"].get("rlogo", {}).keys()) == {1} and
          state["active_alerts"]["rlogo"][1]["kind"] == "blank")

    # 下一轮全正常 -> 只发 blank 的恢复，big_change 无多余恢复
    sent = []
    cfg = {"alert": {"notify_recovery": True, "cooldown_minutes": 60}}
    orig_send = vnc_monitor.alerting.DingTalkWebhook.send_markdown
    vnc_monitor.alerting.DingTalkWebhook.send_markdown = \
        lambda self, title, text, **kw: (sent.append(text) or True)
    try:
        vnc_monitor.handle_recovery(rlogo, [], cfg, state, now + dt.timedelta(minutes=5))
    finally:
        vnc_monitor.alerting.DingTalkWebhook.send_markdown = orig_send
    check("恢复通知只发 1 条（blank）", len(sent) == 1, f"got {len(sent)}")
    if sent:
        check("恢复内容对应原告警", "空白页面" in sent[0] or "blank" in sent[0])


def main() -> int:
    test_filter_alert_kinds()
    test_target_change_alert_switch()
    test_rlogo_end_to_end()
    print(f"\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
