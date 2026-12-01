#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
本机（采集机 162.170）：让 config.json 的 schedule.interval_minutes 真正控制调度。

问题（2026-11-11）
--------------------
平台「展厅大屏巡检间隔」下发到本机 config.json 是成功的（实测已写成 15），
但实际巡检仍是每 5 分钟一轮 —— 因为 Windows 计划任务
「展厅大屏VNC巡检-本机」的触发间隔写死 PT5M，动作是 `vnc_monitor.py --once`，
而 interval_minutes 只在 --loop 模式里用于轮次等待，--once 完全不参与调度。

修复
----
1. vnc_monitor.py 新增 skip_by_interval()：--once 模式按 interval_minutes 判断
   本轮是否真跑（不够就记一行日志秒退），跑完记录结束时间到 data/last_cycle.json。
2. 计划任务触发间隔由 PT5M 改为 PT1M（由部署命令执行）→ 平台改一个值即可改变节奏，
   不再需要改计划任务。
3. app.py 配置页说明补「采集机每分钟检查一次，间隔到点即巡检」。

幂等：new 片段已存在即跳过；ast 校验 + 落盘复读；先备份。
"""
from __future__ import annotations

import ast
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("CYCLEPATCH_ROOT") or Path(__file__).resolve().parent.parent)
STAMP = int(time.time())
VM = ROOT / "vnc_monitor.py"
APP = ROOT / "app.py"

HELPERS = '''# ---------------------------------------------------------------------------
# 巡检间隔节流（--once 模式）
# ---------------------------------------------------------------------------
LAST_CYCLE_PATH = DATA_DIR / "last_cycle.json"


def _last_cycle_end() -> dt.datetime | None:
    """上一轮巡检的结束时间（用于按 interval_minutes 节流）。"""
    try:
        if not LAST_CYCLE_PATH.exists():
            return None
        d = json.loads(LAST_CYCLE_PATH.read_text(encoding="utf-8"))
        return dt.datetime.fromisoformat(str(d.get("end_at") or ""))
    except Exception:
        return None


def _save_cycle_end(now: dt.datetime) -> None:
    """记录本轮巡检结束时间，供下一轮做间隔判断。"""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = LAST_CYCLE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"end_at": now.isoformat(timespec="seconds"),
                                   "end_ts": now.timestamp()}, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(LAST_CYCLE_PATH)
    except Exception as exc:                                  # noqa: BLE001
        log.debug("记录巡检结束时间失败：%s", exc)


def skip_by_interval(cfg: dict, now: dt.datetime | None = None) -> bool:
    """按 schedule.interval_minutes 判断本轮是否该真跑巡检。

    Windows 计划任务固定每分钟拉起一次本程序（间隔写死在任务触发器里），
    真正决定节奏的是这里 —— 平台「展厅大屏巡检间隔」改完下发到本机 config.json 后，
    下一个检查点就生效，不必再改计划任务。
    """
    now = now or dt.datetime.now()
    raw = (cfg.get("schedule") or {}).get("interval_minutes")
    # 注意别用 `or 10`：配置成 0 时会被当成 falsy 兜底成 10，语义就错了
    every = int(raw) if raw not in (None, "") else 10
    if every <= 0:
        return False
    last = _last_cycle_end()
    if last is None:
        return False
    age = (now - last).total_seconds() / 60.0
    if age < every:
        log.info("未到巡检间隔（已过 %.1f 分钟 < %d 分钟），跳过本轮", age, every)
        return True
    return False


'''

REPL = [
    ("vnc_monitor.py", "新增间隔节流函数",
     '''def main() -> int:
    parser = argparse.ArgumentParser(description="展厅大屏 VNC 定时截图巡检")
''',
     HELPERS + '''def main() -> int:
    parser = argparse.ArgumentParser(description="展厅大屏 VNC 定时截图巡检")
'''),
    ("vnc_monitor.py", "--once 按间隔节流",
     '''    if args.loop:
        return cmd_loop(cfg)

    outcomes = run_cycle(cfg, load_state(), force=args.force)
''',
     '''    if args.loop:
        return cmd_loop(cfg)

    # 计划任务每分钟拉起一次本程序；由这里按 schedule.interval_minutes 决定这一轮
    # 是否真跑，使「展厅大屏巡检间隔」配置（平台可改并下发）真正控制实际节奏。
    if not args.force and skip_by_interval(cfg):
        return 0

    outcomes = run_cycle(cfg, load_state(), force=args.force)
'''),
    ("vnc_monitor.py", "记录本轮结束时间",
     '''    log.info("本轮巡检完成：%d 个目标 / %d 块屏，%d 处异常",
             len(outcomes), sum(len(o["screens"]) for o in outcomes), bad)
''',
     '''    log.info("本轮巡检完成：%d 个目标 / %d 块屏，%d 处异常",
             len(outcomes), sum(len(o["screens"]) for o in outcomes), bad)
    _save_cycle_end(dt.datetime.now())
'''),
]

APP_OLD = '''            f"<b>展厅大屏巡检间隔</b>只保留一项：保存时同时作用于平台展厅采集，"
            f"并自动下发到采集机 162.170，下一轮巡检生效（无需重启）。"
'''
APP_NEW = '''            f"<b>展厅大屏巡检间隔</b>只保留一项：保存时同时作用于平台展厅采集，"
            f"并自动下发到采集机 162.170；采集机每分钟检查一次，间隔到点即巡检，无需重启。"
'''


def main() -> int:
    if not VM.exists():
        print("[SKIP] 本机目录没有 vnc_monitor.py（不在采集机上执行）")
        return 0
    text = VM.read_text(encoding="utf-8")
    pending = [(n, l, o, w) for n, l, o, w in REPL if w not in text]
    app_txt = APP.read_text(encoding="utf-8") if APP.exists() else ""
    need_app = bool(app_txt) and APP_OLD in app_txt
    if not pending and not need_app:
        print("[SKIP] 巡检间隔节流补丁已全部应用")
        return 0

    shutil.copy2(VM, VM.with_name(VM.name + ".bak-cycleint-%d" % STAMP))
    print("[BAK] vnc_monitor.py.bak-cycleint-%d" % STAMP)
    for name, label, old, new in pending:
        cnt = text.count(old)
        if cnt != 1:
            raise RuntimeError("[ABORT] %s 锚点命中 %d 次" % (label, cnt))
        text = text.replace(old, new, 1)
        print("[OK] vnc_monitor.py :: %s" % label)
    ast.parse(text)
    VM.write_text(text, encoding="utf-8")
    for key in ("def skip_by_interval(", "_save_cycle_end(dt.datetime.now())",
                "skip_by_interval(cfg)"):
        assert key in VM.read_text(encoding="utf-8"), "落盘校验失败: " + key
    print("[OK] vnc_monitor.py ast + 落盘复读校验通过")

    if need_app:
        shutil.copy2(APP, APP.with_name(APP.name + ".bak-cycleint-%d" % STAMP))
        app_txt = app_txt.replace(APP_OLD, APP_NEW, 1)
        ast.parse(app_txt)
        APP.write_text(app_txt, encoding="utf-8")
        assert APP_NEW in APP.read_text(encoding="utf-8")
        print("[OK] app.py 配置页说明已更新（已备份）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("[FAIL]", exc)
        sys.exit(1)
