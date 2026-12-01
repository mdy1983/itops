# -*- coding: utf-8 -*-
"""只对 rs10 跑一轮完整管线（阶段1.5滑动测试 + 分析 + 记录），验证集成无误。
告警发送被拦截（send_immediately=False 语义）。当前 22:5x，13:00 已过，
会清掉今天 13:00 的幂等标记以触发滑动测试分支。"""
import sys
import datetime as dt
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import vnc_monitor

cfg = vnc_monitor.load_config()
state = vnc_monitor.load_state()

# 只保留 rs10 目标，模拟 13:01 时间点
cfg["targets"] = [t for t in cfg["targets"] if t.get("host") == "192.0.2.14"]
cfg["alert"]["webhook_url"] = ""  # 不真发告警
now = dt.datetime(2026, 9, 11, 13, 1)

# 清掉今天 13:00 幂等标记
done = state.get("scroll_test_done") or {}
for k in [k for k in done if k.startswith("2026-09-11")]:
    del done[k]
state["scroll_test_done"] = done

outcomes = vnc_monitor._run_cycle_inner(
    cfg, state, now=now, force=True,
    trigger="滑动测试管线验证", send_immediately=False)

for o in outcomes:
    print(f"目标: {o['name']}  异常: {len(o['anomalies'])}  错误: {o['error']}")
    for a in o["anomalies"]:
        print(f"  - [{a.kind}] {a.detail[:80]}")
    st = None
    # 从 record.json 读 scroll_test
    import json
    rec = json.loads((o["shots"] / "record.json").read_text(encoding="utf-8"))
    st = rec.get("scroll_test")
    print("  record.scroll_test:", st)
    print("  详情页:", o["shots"] / "report.html")
