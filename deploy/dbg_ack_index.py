#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""调试：今日异常事件与 acks.json 的匹配情况。"""
import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import monitor_ack as ack  # noqa: E402

today = dt.datetime.now().strftime("%Y-%m-%d")
root = ROOT / "shots" / today
acks = ack.load_acks()
now = dt.datetime.now()

print("=== acks.json 有效条目 ===")
for name, per in acks.items():
    for scr, info in (per or {}).items():
        until = ack._parse_ts((info or {}).get("until", ""))
        print("  ", name[:30], "| 屏", scr, "| kind=", (info or {}).get("kind"),
              "| until=", until)

print("=== 今日异常事件与 is_acked 判定 ===")
per_target = {}
for f in sorted(root.glob("*/record.json")):
    try:
        r = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        continue
    per_target.setdefault(r.get("target", ""), []).append(r)

for tname, recs in per_target.items():
    open_evs = {}
    for r in recs:
        tm = str(r.get("time", ""))[11:16]
        bad = {}
        for s in (r.get("screens") or []):
            if s.get("status") and s.get("status") != "ok":
                try:
                    scr = int(s.get("screen") or 1)
                except Exception:
                    scr = 1
                bad[scr] = s.get("status")
        for scr in list(open_evs):
            if scr not in bad and open_evs[scr]["resolved"] is None:
                open_evs[scr]["resolved"] = tm
        for scr, kind in bad.items():
            if scr in open_evs:
                open_evs[scr]["last"] = tm
            else:
                open_evs[scr] = {"kind": kind, "first": tm, "last": tm, "resolved": None}
    for scr, ev in open_evs.items():
        hit = ack.is_acked(tname, scr, ev["kind"], now, acks)
        if hit or tname in acks:
            print("  ", tname[:34], "| 屏", scr, "| kind=", ev["kind"],
                  "| resolved=", ev["resolved"], "| is_acked=", hit)

print("=== 首页今日异常表格状态列 ===")
html = (ROOT / "shots" / "index.html").read_text(encoding="utf-8")
i = html.find("今日异常")
seg = html[i:i + 9000]
for kw in ("🟡 告警中", "✅ 已恢复", "👌 已人工确认"):
    print("  ", kw, "出现", seg.count(kw), "次")
