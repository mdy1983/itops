# -*- coding: utf-8 -*-
"""
test_alert_recovery.py — 告警/恢复通知一一对应回归测试

针对 2026-09-12 下午钉钉群刷屏事故的修复验证：
  1. 持续异常多轮 -> 只在首轮回调告警 + 冷却到期才重发，不再每轮误发恢复
  2. 恢复通知只对「真正发出过告警」的异常发（active_alerts 登记表）
  3. 一条告警只对应一条恢复（发完即出表）
  4. 恢复通知内容引用原告警的时间与类型
  5. 未告警过（如日报轮 send_immediately=False）-> 不发恢复
  6. str/int 屏号键归一化（历史 state 落盘 bug 兼容）

用法：
  python tools/test_alert_recovery.py
"""
import sys
import datetime as dt
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import vnc_monitor
import monitor_detect as detect
from monitor_detect import Anomaly

PASS, FAIL = 0, 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {extra}")


# ---------------------------------------------------------------------------
# mock webhook：记录所有发送的消息
# ---------------------------------------------------------------------------
SENT = []  # [(title, body)]


class FakeWebhook:
    enabled = True
    last_error = ""

    def send_markdown(self, title, text):
        SENT.append((title, text))
        return True


def fresh_env(cooldown=60):
    """构造干净的 state / cfg，并 monkeypatch webhook。"""
    state = {"cooldowns": {}, "baselines": {}, "last_status": {}, "active_alerts": {}}
    cfg = {
        "alert": {"cooldown_minutes": cooldown, "notify_recovery": True,
                  "webhook_url": "https://example.invalid/hook"},
        "report": {"port": 8080},
    }
    SENT.clear()
    orig = vnc_monitor.alerting.DingTalkWebhook
    vnc_monitor.alerting.DingTalkWebhook = lambda **kw: FakeWebhook()
    return state, cfg, orig


TARGET = {"name": "左1上", "host": "203.0.113.4", "screens": 1}
NOW = dt.datetime(2026, 9, 12, 17, 44, 9)


def anomaly(kind=detect.LOW_CONTENT, idx=1):
    return Anomaly(idx, kind, "判定依据", None)


# ---------------------------------------------------------------------------
# 1. 持续异常多轮：冷却 60 分钟内不重发、不误发恢复
# ---------------------------------------------------------------------------
state, cfg, orig = fresh_env(cooldown=60)
try:
    # 轮1：异常出现 -> 发告警（send_alert 成功 -> 登记 + 打冷却标记）
    for a in [anomaly()]:
        vnc_monitor.mark_cooldown(state, "左1上", a, NOW)
    vnc_monitor._register_active_alerts(state, "左1上", [anomaly()], NOW)
    vnc_monitor.handle_recovery(TARGET, [anomaly()], cfg, state, NOW)
    check("轮1: 发出 1 条告警（模拟 send_alert 已登记）", len(SENT) == 0)  # 告警本身由 send_alert 发
    check("轮1: 未误发恢复", not any("恢复" in t for t, _ in SENT))
    check("轮1: 登记表有条目", state["active_alerts"]["左1上"].get(1, {}).get("kind") == detect.LOW_CONTENT)

    # 轮2~4（+5/+10/+15 分钟）：持续异常 -> 无告警（冷却）、无恢复（仍异常）
    for mins in (5, 10, 15):
        t = NOW + dt.timedelta(minutes=mins)
        pending = [a for a in [anomaly()] if not vnc_monitor.in_cooldown(state, "左1上", a, cfg, t)]
        vnc_monitor.handle_recovery(TARGET, [anomaly()], cfg, state, t)
        check(f"轮+{mins}min: 持续异常不重发告警（冷却内）", not pending)
        check(f"轮+{mins}min: 持续异常不发恢复", not any("恢复" in t for t, _ in SENT))

    # 冷却到期（+61 分钟）：异常仍在 -> 告警重发一次（间隔上限机制），但登记表保留最初时间
    t61 = NOW + dt.timedelta(minutes=61)
    pending = [a for a in [anomaly()] if not vnc_monitor.in_cooldown(state, "左1上", a, cfg, t61)]
    check("轮+61min: 冷却到期允许重发告警", len(pending) == 1)
    if pending:
        vnc_monitor._register_active_alerts(state, "左1上", pending, t61)
    info = state["active_alerts"]["左1上"][1]
    check("轮+61min: 登记表保留最初告警时间", info["since"] == NOW.isoformat(timespec="seconds"))
    check("轮+61min: 更新最近通知时间", info["last_notified"] == t61.isoformat(timespec="seconds"))

    # 恢复（+65 分钟）：只发 1 条恢复，引用最初告警时间
    t65 = NOW + dt.timedelta(minutes=65)
    vnc_monitor.handle_recovery(TARGET, [], cfg, state, t65)
    recs = [(t, b) for t, b in SENT if "恢复" in t]
    check("恢复: 只发 1 条", len(recs) == 1, f"got {len(recs)}")
    if recs:
        body = recs[0][1]
        check("恢复: 引用原告警时间 17:44", "17:44" in body, body[:200])
        check("恢复: 引用原告警类型", "内容缺失" in body)
    check("恢复: 登记表已清空", 1 not in state["active_alerts"].get("左1上", {}))

    # 再下一轮正常：不再发恢复
    t70 = NOW + dt.timedelta(minutes=70)
    vnc_monitor.handle_recovery(TARGET, [], cfg, state, t70)
    check("恢复后再正常: 不再发恢复", not any("恢复" in t for t, _ in SENT[1:] if "恢复" in t))
finally:
    vnc_monitor.alerting.DingTalkWebhook = orig

# ---------------------------------------------------------------------------
# 2. 从未告警过（日报轮 send_immediately=False）-> 不发恢复
# ---------------------------------------------------------------------------
state, cfg, orig = fresh_env()
try:
    # 日报轮：检测到异常但 send_immediately=False -> 未调 _register_active_alerts
    vnc_monitor.handle_recovery(TARGET, [anomaly()], cfg, state, NOW)
    # 下一轮恢复正常
    vnc_monitor.handle_recovery(TARGET, [], cfg, state, NOW + dt.timedelta(minutes=5))
    check("未告警过: 恢复正常不发恢复通知", len(SENT) == 0, f"got {SENT}")
finally:
    vnc_monitor.alerting.DingTalkWebhook = orig

# ---------------------------------------------------------------------------
# 3. 历史 state 的 str 屏号键兼容（2026-09-12 刷屏事故的直接根因）
# ---------------------------------------------------------------------------
state, cfg, orig = fresh_env()
try:
    # 模拟历史落盘形态：last_status 键是字符串 '1'
    state["last_status"] = {"左1上": {"1": detect.LOW_CONTENT}}
    # 旧版 handle_recovery 用 str 键差集 -> 每轮都发恢复（事故根因）
    # 新版：恢复只看 active_alerts（int 键），last_status 只供阶段2参考
    vnc_monitor.handle_recovery(TARGET, [anomaly()], cfg, state, NOW)
    check("str键兼容: 持续异常不发恢复", len(SENT) == 0, f"got {SENT}")

    # active_alerts 里的 str 键（历史遗留）也能归一化后正确处理
    state2 = {"cooldowns": {}, "baselines": {}, "last_status": {},
              "active_alerts": {"左1上": {"1": {"kind": detect.LOW_CONTENT,
                                                "since": NOW.isoformat(timespec="seconds")}}}}
    vnc_monitor.handle_recovery(TARGET, [], cfg, state2, NOW + dt.timedelta(minutes=5))
    recs = [t for t, _ in SENT if "恢复" in t]
    check("str键归一化: 历史登记条目正确恢复", len(recs) == 1, f"got {SENT}")
    check("str键归一化: 恢复后出表", not state2["active_alerts"]["左1上"])
finally:
    vnc_monitor.alerting.DingTalkWebhook = orig

# ---------------------------------------------------------------------------
# 4. 多屏目标：一屏恢复另一屏仍异常
# ---------------------------------------------------------------------------
state, cfg, orig = fresh_env()
try:
    target6 = {"name": "右侧6个屏", "host": "203.0.113.5", "screens": 6}
    # 屏1、屏2 同时告警
    vnc_monitor._register_active_alerts(
        state, "右侧6个屏", [anomaly(detect.BLANK, 1), anomaly(detect.CRASH, 2)], NOW)
    # 屏1 恢复、屏2 仍异常
    vnc_monitor.handle_recovery(
        target6, [anomaly(detect.CRASH, 2)], cfg, state, NOW + dt.timedelta(minutes=5))
    recs = [(t, b) for t, b in SENT if "恢复" in t]
    check("多屏: 屏1恢复屏2未恢复 -> 发1条恢复", len(recs) == 1)
    if recs:
        check("多屏: 恢复只提屏1", "第 1 屏" in recs[0][1] and "第 2 屏" not in recs[0][1].split("**对应的原告警**")[-1])
        check("多屏: 屏2 仍在登记表", 2 in state["active_alerts"]["右侧6个屏"])
        check("多屏: 屏1 已出表", 1 not in state["active_alerts"]["右侧6个屏"])
    # 屏2 也恢复 -> 再发 1 条（只含屏2）
    vnc_monitor.handle_recovery(target6, [], cfg, state, NOW + dt.timedelta(minutes=10))
    recs2 = [(t, b) for t, b in SENT if "恢复" in t]
    check("多屏: 屏2恢复后再发1条", len(recs2) == 2, f"got {len(recs2)}")
    if len(recs2) == 2:
        check("多屏: 第二条恢复只提屏2", "第 2 屏" in recs2[1][1] and "第 1 屏" not in recs2[1][1].split("**对应的原告警**")[-1])
finally:
    vnc_monitor.alerting.DingTalkWebhook = orig

# ---------------------------------------------------------------------------
# 5. BIG_CHANGE 不登记（一次性事件无恢复）
# ---------------------------------------------------------------------------
state, cfg, orig = fresh_env()
try:
    vnc_monitor._register_active_alerts(state, "左1上", [anomaly(detect.BIG_CHANGE)], NOW)
    check("BIG_CHANGE: 不登记", not state["active_alerts"].get("左1上"))
    vnc_monitor.handle_recovery(TARGET, [], cfg, state, NOW + dt.timedelta(minutes=5))
    check("BIG_CHANGE: 不发恢复", not any("恢复" in t for t, _ in SENT))
finally:
    vnc_monitor.alerting.DingTalkWebhook = orig

# ---------------------------------------------------------------------------
# 6. 通知开关关闭时不发（但表要清，避免日后误发）
# ---------------------------------------------------------------------------
state, cfg, orig = fresh_env()
try:
    cfg["alert"]["notify_recovery"] = False
    vnc_monitor._register_active_alerts(state, "左1上", [anomaly()], NOW)
    vnc_monitor.handle_recovery(TARGET, [], cfg, state, NOW + dt.timedelta(minutes=5))
    check("开关关闭: 不发恢复", not any("恢复" in t for t, _ in SENT))
    check("开关关闭: 登记表已清", not state["active_alerts"].get("左1上"))
finally:
    vnc_monitor.alerting.DingTalkWebhook = orig

print()
print("=" * 60)
print(f"告警/恢复对应回归：{PASS} 通过 / {FAIL} 失败")
sys.exit(0 if FAIL == 0 else 1)
