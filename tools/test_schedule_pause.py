# -*- coding: utf-8 -*-
"""巡检排期「临时暂停 / 临时补巡」回归测试

需求（2026-09-19）：今天（9/19 周六）停止截图监控，明天（9/20 周日）恢复监控。

实现：schedule 增加两个例外日期列表（YYYY-MM-DD，过期自动失效）
  * skip_dates  临时暂停日：当天不巡检、也不发日报
  * extra_dates 临时补巡日：即使不在 days 内也巡（时间窗仍生效）

覆盖：
  1. window_decision：常规日 / 暂停日 / 补巡日 / 时段边界 / 过期自动失效
  2. 暂停日时日报也不发（cmd_daily_report）
  3. --force 可人工覆盖（紧急补发/补跑）
全部离线：run_cycle 与钉钉发送都打桩，state 落到临时目录。
"""
import datetime as dt
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import monitor_alert  # noqa: E402
import vnc_monitor  # noqa: E402

PASS = FAIL = 0
CFG = {"schedule": {"days": [1, 2, 3, 4, 5], "start": "09:00", "end": "20:00",
                    "interval_minutes": 5,
                    "skip_dates": ["2026-09-19"],
                    "extra_dates": ["2026-09-20"]}}


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name}  {detail}")


def T(y, m, d, hh, mm, ss=0):
    return dt.datetime(y, m, d, hh, mm, ss)


def test_window():
    print("--- 1. window_decision（2026-09-21 起按日历）---")
    cases = [
        # (说明, 时刻, 期望能否巡检, 原因须包含)
        ("暂停日（9/19 周六，在 skip_dates）", T(2026, 9, 19, 10, 0), False, "skip_dates"),
        ("暂停日清晨也应跳过", T(2026, 9, 19, 9, 0), False, "skip_dates"),
        ("周六 9/26 = 中秋法定节假日 → 不监控", T(2026, 9, 26, 10, 0), False, "法定节假日"),
        ("补巡日（9/20 周日）可巡检", T(2026, 9, 20, 10, 0), True, "补巡"),
        ("补巡日时段边界 09:00", T(2026, 9, 20, 9, 0), True, "补巡"),
        ("补巡日时段边界 20:00", T(2026, 9, 20, 20, 0), True, "补巡"),
        ("补巡日超时段（21:00）不跑", T(2026, 9, 20, 21, 0), False, "补巡"),
        ("补巡日早于时段（08:30）不跑", T(2026, 9, 20, 8, 30), False, "不在巡检时段"),
        ("周日 9/27 = 中秋法定节假日 → 不监控", T(2026, 9, 27, 10, 0), False, "法定节假日"),
        ("普通周六（11/7 非节假日）→ 不巡检", T(2026, 11, 7, 10, 0), False, "不巡检"),
        ("普通周六（任何时段）都不巡", T(2026, 11, 7, 8, 59), False, "不巡检"),
        ("国庆 10/3（周六）→ 不监控", T(2026, 10, 3, 10, 0), False, "法定节假日"),
        ("调休补班周六 10/10 → 监控", T(2026, 10, 10, 10, 0), True, "工作日"),
        ("普通周日（11/8）不巡", T(2026, 11, 8, 10, 0), False, "schedule.days"),
    ]
    for label, when, expect, kw in cases:
        ok, why = vnc_monitor.window_decision(CFG, when)
        good = (ok == expect) and (kw in why)
        check(f"{label} -> {expect}", good, f"ok={ok} why={why!r}")

    check("within_window 与 window_decision 一致",
          vnc_monitor.within_window(CFG, T(2026, 9, 19, 10, 0)) is False
          and vnc_monitor.within_window(CFG, T(2026, 11, 7, 10, 0)) is False)

    # follow_calendar=false：退回旧的 days 列表行为（日历库不可用时的兜底）
    plain = {"schedule": {"days": [1, 2, 3, 4, 5, 6], "start": "09:00", "end": "20:00",
                          "follow_calendar": False}}
    check("follow_calendar=false：周六巡 / 周日不巡",
          vnc_monitor.within_window(plain, T(2026, 11, 7, 10, 0)) is True
          and vnc_monitor.within_window(plain, T(2026, 11, 8, 10, 0)) is False)
    check("空列表 skip_dates 不误伤",
          vnc_monitor.within_window({"schedule": {"days": [1, 2, 3, 4, 5, 6],
                                                  "start": "09:00", "end": "20:00",
                                                  "follow_calendar": False,
                                                  "skip_dates": [], "extra_dates": []}},
                                    T(2026, 11, 7, 10, 0)) is True)
    # days 改成含周日时，周日自然也会巡（extra_dates 非必需）
    allweek = {"schedule": {"days": [1, 2, 3, 4, 5, 6, 7], "start": "09:00", "end": "20:00",
                            "follow_calendar": False}}
    check("days 含 7 时周日可巡",
          vnc_monitor.within_window(allweek, T(2026, 11, 8, 10, 0)) is True)
    # 配置手工覆盖优先级最高
    hol = {"schedule": {"days": [1, 2, 3, 4, 5, 6], "start": "09:00", "end": "20:00",
                        "holidays": ["2026-11-07"]}}
    check("holidays 手工覆盖：周六也不巡",
          vnc_monitor.within_window(hol, T(2026, 11, 7, 10, 0)) is False)
    extra_wd = {"schedule": {"days": [1, 2, 3, 4, 5, 6], "start": "09:00", "end": "20:00",
                             "extra_workdays": ["2026-11-08"]}}
    check("extra_workdays 手工覆盖：周日也巡",
          vnc_monitor.within_window(extra_wd, T(2026, 11, 8, 10, 0)) is True)


def test_alert_window():
    print("--- 1b. 告警时间窗（09:30-20:00，监控 08:30 起）---")
    cfg = {"schedule": {"days": [1, 2, 3, 4, 5, 6], "start": "08:30", "end": "20:00",
                        "alert_start": "09:30"}}
    cases = [
        ("08:45：只监控+自动恢复，不告警", T(2026, 9, 21, 8, 45), False),
        ("09:29：还没到告警窗", T(2026, 9, 21, 9, 29), False),
        ("09:30：告警窗开始", T(2026, 9, 21, 9, 30), True),
        ("19:00：正常告警", T(2026, 9, 21, 19, 0), True),
        ("20:10：窗口已结束", T(2026, 9, 21, 20, 10), False),
    ]
    for label, when, expect in cases:
        ok, _why = vnc_monitor.alert_window_decision(cfg, when)
        check(f"{label} -> {expect}", ok == expect, _why)


class FakeWebhook:
    calls: list = []

    def __init__(self, webhook_url="", secret="", at_mobiles=None, at_all=False, timeout=15):
        self.webhook_url = webhook_url
        self.enabled = bool(webhook_url)

    def send_markdown(self, title, text):
        FakeWebhook.calls.append((title, text))
        return True

    def send_action_card(self, *a, **kw):
        FakeWebhook.calls.append(("card", a))
        return True

    def send_text(self, text):
        FakeWebhook.calls.append(("text", text))
        return True


def test_daily_report(tmp: Path):
    print("--- 2. 暂停日不发日报 ---")
    today = dt.date.today().strftime("%Y-%m-%d")
    state_path = tmp / "state.json"
    vnc_monitor.STATE_PATH = state_path
    vnc_monitor.DATA_DIR = tmp

    calls = {"cycle": 0}

    def fake_cycle(cfg, state, **kw):
        calls["cycle"] += 1
        return []

    orig_cycle = vnc_monitor.run_cycle
    vnc_monitor.run_cycle = fake_cycle       # type: ignore[assignment]
    FakeWebhook.calls.clear()
    monitor_alert.DingTalkWebhook = FakeWebhook  # type: ignore[assignment]

    cfg_skip = {"schedule": {"days": [1, 2, 3, 4, 5, 6], "start": "09:00", "end": "20:00",
                             "skip_dates": [today]},
                "alert": {"webhook_url": "http://fake", "daily_report": {"enabled": True, "time": "09:30"}}}

    try:
        rc = vnc_monitor.cmd_daily_report(cfg_skip)
        check("暂停日日报返回 0（正常跳过）", rc == 0, f"rc={rc}")
        check("暂停日不跑巡检", calls["cycle"] == 0, f"cycle={calls['cycle']}")
        check("暂停日不发钉钉消息", not FakeWebhook.calls, str(FakeWebhook.calls))

        rc2 = vnc_monitor.cmd_daily_report(cfg_skip, force=True)
        check("--force 可覆盖暂停（紧急补发）", rc2 == 0, f"rc={rc2}")
        check("--force 时会真的发消息", bool(FakeWebhook.calls))
        # 2026-09-21 起：日报不再自己跑检测轮（检测程序只有巡检调度一个），
        # 改为汇总当天巡检记录 → cycle 恒为 0
        check("日报不再自己跑检测轮", calls["cycle"] == 0, f"cycle={calls['cycle']}")

        # 非暂停日：正常发（先清掉上一步 --force 写下的「今天已发」标记）
        calls["cycle"] = 0
        FakeWebhook.calls.clear()
        state_path.unlink(missing_ok=True)
        cfg_normal = {"schedule": {"days": [1, 2, 3, 4, 5, 6], "start": "08:30", "end": "20:00",
                                   "skip_dates": []},
                      "alert": {"webhook_url": "http://fake",
                                "daily_report": {"enabled": True, "time": "09:30"}}}
        rc3 = vnc_monitor.cmd_daily_report(cfg_normal)
        check("非暂停日发日报", rc3 == 0 and bool(FakeWebhook.calls), f"rc={rc3}")
        check("日报内容含结论", any("大屏巡检日报" in c[0] for c in FakeWebhook.calls))
        check("日报不再自己跑检测轮（非暂停日）", calls["cycle"] == 0, f"cycle={calls['cycle']}")
    finally:
        vnc_monitor.run_cycle = orig_cycle  # type: ignore[assignment]


def test_cycle_skip_uses_refusal_reason():
    print("--- 3. 巡检主流程的跳过日志 ---")
    # run_cycle 在窗口外应当直接返回 []，不连 VNC
    cfg = {"schedule": {"days": [1, 2, 3, 4, 5, 6], "start": "09:00", "end": "20:00",
                        "skip_dates": ["2026-09-19"]}}
    out = vnc_monitor.run_cycle(cfg, {"cooldowns": {}, "baselines": {}, "last_status": {}},
                                now=T(2026, 9, 19, 11, 0), force=False)
    check("暂停日 run_cycle 直接返回空（不采集）", out == [], str(out))
    out2 = vnc_monitor.run_cycle(cfg, {"cooldowns": {}, "baselines": {}, "last_status": {}},
                                 now=T(2026, 9, 27, 11, 0), force=False)
    check("普通周日 run_cycle 也直接返回空", out2 == [], str(out2))


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="sched_test_"))
    test_window()
    test_alert_window()
    test_daily_report(tmp)
    test_cycle_skip_uses_refusal_reason()
    print("=" * 60)
    print(f"结果：{PASS} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
