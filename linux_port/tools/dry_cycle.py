# -*- coding: utf-8 -*-
"""干跑一轮巡检：完整走采集+检测+报表，但不发钉钉告警。

用于迁移验证：把服务端的判定结果和本机（Windows）同一时刻的结果对齐。

用法（在 /opt/exh-monitor 下）:
    ./venv/bin/python tools/dry_cycle.py            # 全部目标
    ./venv/bin/python tools/dry_cycle.py bs1 rs10   # 只跑指定目标
    ./venv/bin/python tools/dry_cycle.py --shot     # 同时保存每屏截图便于肉眼核对
"""
from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import exh_monitor as M                                # noqa: E402

LOG = BASE / "logs" / "dry_cycle.log"


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(LOG, encoding="utf-8")])
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    cfg = M.load_config()
    if args:
        want = {a.lower() for a in args}
        cfg["targets"] = [t for t in cfg.get("targets", [])
                          if str(t.get("slug", "")).lower() in want
                          or t.get("host") in args]

    state = M.load_state()
    t0 = time.time()
    log_mark = len(state.get("active_alerts") or {})
    print("目标数 %d，开始干跑（不发钉钉）…" % len(cfg.get("targets", [])))
    try:
        outcomes = M.run_cycle(cfg, state, force=True, send_immediately=False)
    finally:
        import exh_screen                                  # noqa: E402
        exh_screen.shutdown_all()      # 干跑结束必须收会话，否则留孤儿进程
    print("\n耗时 %.0fs\n" % (time.time() - t0))

    print("%-8s %-16s %-6s %-28s %s" % ("slug", "host", "屏数", "判定", "OCR 摘要"))
    print("-" * 130)
    bad_total = 0
    for o in outcomes:
        t = o["target"]
        slug = str(t.get("slug") or "")
        for s in o["screens"]:
            bad = (s.get("status") or "ok") != "ok"
            bad_total += 1 if bad else 0
            ocr = (s.get("ocr") or "").replace("\n", " ")
            print("%-8s %-16s %-6s %-28s %s" % (
                slug, t.get("host"), "屏%s" % s.get("index"),
                ("⚠️ " if bad else "✅ ") + str(s.get("status"))[:24] + " " + str(s.get("detail"))[:20],
                ocr[:46]))
    print("-" * 130)
    print("异常屏 %d / %d" % (bad_total, sum(len(o["screens"]) for o in outcomes)))
    after = len(state.get("active_alerts") or {})
    print("告警登记表：干跑前 %d 条 → 干跑后 %d 条（干跑不发告警，正常情况下应只增不减）"
          % (log_mark, after))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
