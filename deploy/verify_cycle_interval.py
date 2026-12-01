#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""验证 --once 的间隔节流：到点才跑、不到点跳过、中途成功不影响。"""
import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import vnc_monitor as vm  # noqa: E402

cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
every = int((cfg.get("schedule") or {}).get("interval_minutes") or 10)
print("config.schedule.interval_minutes =", every)

tmp = Path(tempfile.gettempdir()) / "vncmon_cycle_test.json"
vm.LAST_CYCLE_PATH = tmp
if tmp.exists():
    tmp.unlink()

now = dt.datetime.now()

print("=== 1. 从未跑过（无 last_cycle）→ 应真跑 ===")
r = vm.skip_by_interval(cfg, now)
print("skip =", r)
assert r is False

print("=== 2. 刚跑完（0 分钟前）→ 应跳过 ===")
vm._save_cycle_end(now)
r = vm.skip_by_interval(cfg, now + dt.timedelta(minutes=1))
print("skip =", r)
assert r is True

print("=== 3. 到点之后（%d 分钟前）→ 应真跑 ===" % (every + 1))
r = vm.skip_by_interval(cfg, now + dt.timedelta(minutes=every + 1))
print("skip =", r)
assert r is False

print("=== 4. 边界：恰好差 0.2 分钟 → 应跳过 ===")
vm._save_cycle_end(now)
r = vm.skip_by_interval(cfg, now + dt.timedelta(minutes=every - 0.2))
print("skip =", r)
assert r is True

print("=== 5. 间隔设为 0 → 永不错过（保持旧行为） ===")
r = vm.skip_by_interval({"schedule": {"interval_minutes": 0}}, now)
print("skip =", r)
assert r is False

if tmp.exists():
    tmp.unlink()
print("ALL_ASSERTIONS = True")
