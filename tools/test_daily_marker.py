# -*- coding: utf-8 -*-
"""test_daily_marker.py — 回归测试：提前发送日报不应占用当天名额。

复现昨晚的事故：凌晨手动发了一次日报，把「当天已发」标记写了，
导致 09:30 的正式任务被幂等保护拦下、一条都没发出去。

本测试把日报时间改成 23:59（未来），然后 force 发一次，断言标记**没有**被写。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vnc_monitor as vm          # noqa: E402
import monitor_alert as ma        # noqa: E402

SENT = {}
ma.DingTalkWebhook.send_markdown = lambda self, title, text: (SENT.update(t=title) or True)
vm.alerting.DingTalkWebhook.send_markdown = ma.DingTalkWebhook.send_markdown


def main() -> int:
    today = vm.dt.datetime.now().strftime("%Y-%m-%d")

    state = vm.load_state()
    state["last_daily_report"] = "2026-01-01"      # 清成过去的日期
    vm.save_state(state)

    cfg = vm.load_config()
    cfg["alert"].setdefault("daily_report", {})["time"] = "23:59"   # 模拟“现在还没到点”

    print(f"[1] 当前时间早于日报时间 23:59，force 发送一次日报……")
    rc = vm.cmd_daily_report(cfg, force=True)

    after = vm.load_state().get("last_daily_report")
    print(f"[2] 发送返回码={rc}，钉钉标题={SENT.get('t')}")
    print(f"[3] 发送后 last_daily_report = {after}")

    ok = (after != today)
    print("=" * 56)
    print(f"{'✅ PASS' if ok else '❌ FAIL'} —— 提前发送"
          f"{'没有' if ok else '不应该地'}占用当天({today})名额")
    print("=" * 56)

    # 把状态恢复成真实情况
    st = vm.load_state()
    st["last_daily_report"] = today
    vm.save_state(st)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
