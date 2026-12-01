# -*- coding: utf-8 -*-
"""实机验证滑动测试：清掉 13:00 幂等标记，以 13:00 时间点跑一次 run_scroll_test"""
import sys
import datetime as dt
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import vnc_monitor

cfg = vnc_monitor.load_config()
state = vnc_monitor.load_state()
target = next(t for t in cfg["targets"] if t.get("host") == "192.0.2.14")

# 清掉今天的幂等标记，让 13:00 测试可以触发
done = state.get("scroll_test_done") or {}
removed = [k for k in done if k.startswith("2026-09-11")]
for k in removed:
    del done[k]
if removed:
    state["scroll_test_done"] = done
    vnc_monitor.save_state(state)
print("已清除幂等标记:", removed)

due = vnc_monitor.scroll_test_due(cfg, target, state, dt.datetime(2026, 9, 11, 13, 1))
print("13:01 触发检查 ->", due)

# 生产路径里阶段1已 ensure_viewer，这里补上同样的连接确保流程
print("建立 VNC 连接...")
vnc_monitor.ensure_viewer(target, cfg)

shots = vnc_monitor.archive_dir(target, dt.datetime(2026, 9, 11, 13, 1))
shots.mkdir(parents=True, exist_ok=True)
res = vnc_monitor.run_scroll_test(target, cfg, dt.datetime(2026, 9, 11, 13, 1), shots_dir=shots)
print("实机滑动测试结果:")
for k, v in res.items():
    print(f"  {k}: {v}")
