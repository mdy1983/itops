# -*- coding: utf-8 -*-
"""test_daily_off.py — 回归测试：取消「单独的大屏巡检日报」

需求（2026-09-22）：不再往钉钉群发单独的大屏巡检日报，展厅大屏的情况统一并进
IT统一运维平台的「IT统一运维日报」（mon_daily.py，汇总展厅/交换机/空调/服务器）。

实现：`alert.daily_report.enabled` 作为总开关，**两条自动路径都听它的**：
  * 常驻巡检循环  —— `daily_due()` 返回 False（顺便不再被日报顶掉一轮巡检）
  * 计划任务      —— `vnc_monitor.py --daily-report` 直接跳过并返回 0
人工应急补发仍可用 `--daily-report --force`（不受开关限制，也不占用「今天已发」标记）。

不联网、不发钉钉：webhook 与 run_cycle 全部打桩，state 落到临时目录。
"""
import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import monitor_alert                                                # noqa: E402
import vnc_monitor                                                  # noqa: E402

PASS = FAIL = 0


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("[PASS] %s" % name)
    else:
        FAIL += 1
        print("[FAIL] %s  %s" % (name, detail))


def T(y, m, d, hh, mm):
    return dt.datetime(y, m, d, hh, mm)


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


MON = "2026-09-22"          # 周一
CFG_BASE = {
    "schedule": {"days": [1, 2, 3, 4, 5, 6], "start": "08:30", "end": "20:00",
                 "alert_start": "09:30", "interval_minutes": 5},
    "targets": [{"name": "测试目标", "screens": 1}],
    "alert": {"webhook_url": "http://fake"},
}


def cfg_with(enabled, time_str="09:30"):
    c = json.loads(json.dumps(CFG_BASE))
    c["alert"]["daily_report"] = {"enabled": enabled, "time": time_str}
    return c


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dailyoff_"))
    vnc_monitor.STATE_PATH = tmp / "state.json"
    vnc_monitor.DATA_DIR = tmp
    FakeWebhook.calls.clear()
    monitor_alert.DingTalkWebhook = FakeWebhook              # type: ignore[assignment]
    cycles = {"n": 0}

    def fake_cycle(cfg, state, **kw):
        cycles["n"] += 1
        return []

    vnc_monitor.run_cycle = fake_cycle                       # type: ignore[assignment]

    # ---- 1. daily_due：常驻循环里的判定 ----
    print("--- 1. daily_due（常驻巡检里「这轮发日报还是巡检」）---")
    now_after = T(2026, 9, 22, 9, 31)          # 过了 09:30
    now_before = T(2026, 9, 22, 9, 29)         # 还没到
    st = {}

    check("关掉日报：到点也不发（改为继续巡检）",
          vnc_monitor.daily_due(cfg_with(False), st, now_after) is False)
    check("关掉日报：没到点更不发",
          vnc_monitor.daily_due(cfg_with(False), st, now_before) is False)
    check("开着日报：到点且今天没发过 → 发",
          vnc_monitor.daily_due(cfg_with(True), st, now_after) is True)
    check("开着日报：今天已发过 → 不发",
          vnc_monitor.daily_due(cfg_with(True), {"last_daily_report": MON}, now_after) is False)
    check("开着日报：没到点 → 不发",
          vnc_monitor.daily_due(cfg_with(True), st, now_before) is False)
    check("开着日报：不在巡检时间窗（周日）→ 不发",
          vnc_monitor.daily_due(cfg_with(True), st, T(2026, 9, 27, 10, 0)) is False)
    check("暂停日（skip_dates）→ 不发",
          vnc_monitor.daily_due({**cfg_with(True),
                                 "schedule": {**CFG_BASE["schedule"], "skip_dates": [MON]}},
                                st, now_after) is False)
    check("老配置缺 daily_report 段 → 按默认开着（向后兼容）",
          vnc_monitor.daily_due({"schedule": CFG_BASE["schedule"],
                                 "alert": {"webhook_url": "http://fake"}}, st, now_after) is True)
    check("时间格式写坏 → 不发且不抛异常",
          vnc_monitor.daily_due(cfg_with(True, "9点30"), st, now_after) is False)

    # ---- 2. cmd_daily_report：计划任务与手动命令 ----
    print("--- 2. cmd_daily_report（计划任务 / 命令行）---")
    FakeWebhook.calls.clear()
    state = {}
    rc = vnc_monitor.cmd_daily_report(cfg_with(False), force=False)
    check("关掉日报：直接跳过并返回 0", rc == 0, "rc=%s" % rc)
    check("关掉日报：一条钉钉消息都不发", not FakeWebhook.calls, str(FakeWebhook.calls))
    check("关掉日报：不占用「今天已发」标记（以后恢复当天也能发）",
          vnc_monitor.load_state().get("last_daily_report") != MON,
          str(vnc_monitor.load_state().get("last_daily_report")))
    check("关掉日报：不补跑巡检轮", cycles["n"] == 0, "cycle=%d" % cycles["n"])

    FakeWebhook.calls.clear()
    cycles["n"] = 0
    rc = vnc_monitor.cmd_daily_report(cfg_with(False), force=True)
    check("应急补发：--force 仍能发（开关不拦人工补发）", rc == 0 and bool(FakeWebhook.calls),
          "rc=%s calls=%d" % (rc, len(FakeWebhook.calls)))
    check("应急补发：内容仍是「大屏巡检日报」",
          any("大屏巡检日报" in c[0] for c in FakeWebhook.calls), str(FakeWebhook.calls[:1])[:80])

    FakeWebhook.calls.clear()
    cycles["n"] = 0
    p = tmp / "state.json"
    if p.exists():
        p.unlink()
    rc = vnc_monitor.cmd_daily_report(cfg_with(True), force=False)
    check("开关开着时（没改坏原逻辑）：正常发送", rc == 0 and bool(FakeWebhook.calls),
          "rc=%s calls=%d" % (rc, len(FakeWebhook.calls)))

    # ---- 3. 现场配置自检 ----
    print("--- 3. 现场 config.json 与安装脚本 ---")
    try:
        live = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
        dr = (live.get("alert") or {}).get("daily_report") or {}
        check("现场 config：大屏日报已关闭（enabled=false）", dr.get("enabled") is False,
              json.dumps(dr, ensure_ascii=False)[:100])
        check("现场 config：保留日报时间（恢复时无需重配）", bool(dr.get("time")), str(dr.get("time")))
    except Exception as e:                                   # noqa: BLE001
        check("现场 config 可读", False, str(e))

    src = (BASE / "vnc_monitor.py").read_text(encoding="utf-8")
    check("常驻循环改用 daily_due（不再内联判定）",
          "if daily_due(cfg, state, now):" in src and "dr.get(\"enabled\", True) and within_window" not in src)
    check("cmd_daily_report 里有总开关且 force 可绕过",
          "if not force and not dr_cfg.get(\"enabled\", True):" in src)
    check("人工补发入口仍在（daily_report.bat 用 --force）",
          (BASE / "daily_report.bat").exists()
          and "--daily-report --force" in (BASE / "daily_report.bat").read_text(
              encoding="utf-8", errors="replace"))

    print("=" * 60)
    print("结果：%d 通过 / %d 失败" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
