# -*- coding: utf-8 -*-
"""诊断 Redis/落盘快照的计数器版本与写入情况。"""
import sys, json, os
sys.path.insert(0, "/opt/mon-platform")
import mon_traffic as m

r = m._redis()
print("redis obj:", bool(r))
if r:
    raw = r.get(m.CACHE_KEY)
    print("redis raw len:", len(raw) if raw else 0)
    if raw:
        d = json.loads(raw)
        print("redis ver:", d.get("_counter_ver"), "ctrs:", len(d.get("_port_counters") or {}),
              "ts:", d.get("ts"), "cached_at:", d.get("_cached_at"))

d2 = m.load_snapshot()[0] or {}
print("snap ver:", d2.get("_counter_ver"), "ctrs:", len(d2.get("_port_counters") or {}),
      "ts:", d2.get("ts"), "cached_at:", d2.get("_cached_at"))
print("SNAP_FILE:", m.SNAP_FILE, "exists:", os.path.exists(m.SNAP_FILE),
      "mtime:", os.path.getmtime(m.SNAP_FILE) if os.path.exists(m.SNAP_FILE) else None)

# 手动测一次落盘（写入当前快照 + 版本标记，验证权限/SELinux）
try:
    ok = m.save_snapshot(dict(d2))
    print("save_snapshot ->", ok, "new mtime:", os.path.getmtime(m.SNAP_FILE))
except Exception as e:
    print("save_snapshot EXC:", repr(e))
