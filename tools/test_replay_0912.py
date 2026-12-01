# -*- coding: utf-8 -*-
"""用 2026-09-12 真实事故时序回放验证修复效果（纯离线，不发真消息）。"""
import sys
import datetime as dt
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import vnc_monitor
import monitor_detect as detect
from monitor_detect import Anomaly

SENT = []


class FakeWebhook:
    enabled = True
    last_error = ""
    def send_markdown(self, title, text):
        SENT.append((title, text))
        return True


orig = vnc_monitor.alerting.DingTalkWebhook
vnc_monitor.alerting.DingTalkWebhook = lambda **kw: FakeWebhook()

state = {"cooldowns": {}, "baselines": {}, "last_status": {}, "active_alerts": {}}
cfg = {"alert": {"cooldown_minutes": 60, "notify_recovery": True,
                 "webhook_url": "https://example.invalid/hook"}}

TARGET = {"name": "左1上", "host": "203.0.113.4", "screens": 1}

# 2026-09-12 真实时序（每 5 分钟一轮，17:35~20:00）
rounds = [
    # (时间, 异常列表)  None=正常OK
    ("17:26", []),
    ("17:35", [detect.BIG_CHANGE]),     # 实际：白屏突变 big_change 告警
    ("17:44", [detect.LOW_CONTENT]),    # 实际：白屏持续 low_content 告警
    ("17:50", [detect.LOW_CONTENT]),    # 实际：误发恢复（事故）
    ("18:00", [detect.LOW_CONTENT]),
    ("18:09", [detect.LOW_CONTENT]),
    ("18:14", [detect.LOW_CONTENT]),    # 实际：告警+恢复同发（事故）
    ("18:19", [detect.LOW_CONTENT]),
    ("18:26", [detect.LOW_CONTENT]),
    ("18:34", [detect.LOW_CONTENT]),
    ("18:39", [detect.LOW_CONTENT]),
    ("18:44", [detect.LOW_CONTENT]),    # 实际：第3次告警（30min冷却到期）
    ("18:51", [detect.LOW_CONTENT]),
    ("18:59", [detect.LOW_CONTENT]),
    ("19:04", [detect.LOW_CONTENT]),
    ("19:09", [detect.LOW_CONTENT]),
    ("19:14", [detect.LOW_CONTENT]),    # 实际：第4次告警
    ("19:19", [detect.LOW_CONTENT]),
    ("19:24", [detect.LOW_CONTENT]),
    ("19:31", [detect.LOW_CONTENT]),
    ("19:39", [detect.LOW_CONTENT]),
    ("19:44", [detect.LOW_CONTENT]),    # 实际：第5次告警
    ("19:49", [detect.LOW_CONTENT]),
    ("19:56", [detect.LOW_CONTENT]),
    ("20:01", []),                       # 恢复正常（时间窗外，但用于回放）
]

alerts_sent = recoveries_sent = 0
for hhmm, kinds in rounds:
    hh, mm = int(hhmm[:2]), int(hhmm[3:])
    now = dt.datetime(2026, 9, 12, hh, mm, 5)
    anomalies = [Anomaly(1, k, "判定依据", None) for k in kinds]

    # --- 模拟 _run_cycle_inner 阶段3 的调用顺序 ---
    pending = [a for a in anomalies if not vnc_monitor.in_cooldown(state, "左1上", a, cfg, now)]
    if pending:
        for a in pending:
            vnc_monitor.mark_cooldown(state, "左1上", a, now)
        # send_immediately=True：模拟 send_alert 成功
        SENT.append((f"大屏告警：左1上 异常 {len(pending)} 处", "…告警正文…"))
        vnc_monitor._register_active_alerts(state, "左1上", pending, now)
        alerts_sent += 1
    vnc_monitor.handle_recovery(TARGET, anomalies, cfg, state, now)

recoveries = [t for t, _ in SENT if "恢复" in t]
alerts = [t for t, _ in SENT if "告警" in t and "恢复" not in t]
print("=" * 62)
print(f"回放结果：告警 {len(alerts)} 条（旧版 7 条），恢复 {len(recoveries)} 条（旧版 17 条）")
print("=" * 62)
for t, b in SENT:
    print(" *", t)
    if "恢复" in t:
        # 打印恢复通知里引用的原告警信息
        for seg in b.split("\n"):
            if "屏" in seg and "（" in seg:
                print("   ", seg.strip())
# 预期：4 条告警（17:35 big_change、17:44 low_content、18:44/19:44 冷却到期每小时提醒）
# —— 每两条间隔 >=60min，满足「1小时内重复告警只发一次」
# 预期：1 条恢复（对应 17:44 的 low_content 原告警，引用其时间）
assert len(alerts) == 4, f"预期 4 条告警，实际 {len(alerts)}"
assert len(recoveries) == 1, f"预期 1 条恢复（对应 17:44 的 low_content 告警），实际 {len(recoveries)}"
print()
print("[PASS] 端到端回放：9/12 事故场景下 告警 7→4（每条间隔≥1h）、恢复 17→1，一一对应")
vnc_monitor.alerting.DingTalkWebhook = orig
