#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
本机（采集机 162.170）：新增 /bot/config 接口，接收平台下发的「展厅巡检间隔」。

改动（report_server.py）
1. do_GET 白名单加 /bot/config
2. handle_bot 加分支：校验 token 后，把 schedule.interval_minutes 原子写回
   config.json（tmp + replace），返回 old/new。范围限制 1~120 分钟。
   巡检 --once 每轮重新加载 config.json，下一轮自动生效，无需重启服务。

幂等：new 片段存在即跳过；ast 校验 + 落盘复读；先备份。
"""
from __future__ import annotations

import ast
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("EXHMERGE_LOCAL_ROOT")
            or Path(__file__).resolve().parent.parent)
SRC = ROOT / "report_server.py"
STAMP = int(time.time())

REPL = [
    ("do_GET 白名单",
     '''        if p in ("/bot/refresh", "/bot/acks", "/bot/unack"):
            return self.handle_bot(parsed)
''',
     '''        if p in ("/bot/refresh", "/bot/acks", "/bot/unack", "/bot/config"):
            return self.handle_bot(parsed)
'''),
    ("handle_bot 下发分支",
     '''        path = parsed.path.rstrip("/")
        target = (qs.get("target") or [""])[0].strip()
        try:
            bot = _bot()
''',
     '''        path = parsed.path.rstrip("/")
        target = (qs.get("target") or [""])[0].strip()
        # 平台配置页下发「展厅大屏巡检间隔」：直接改本机 config.json。
        # 巡检 --once 每轮重新加载配置，下一轮自动生效，无需重启服务。
        if path == "/bot/config":
            raw = (qs.get("interval") or [""])[0].strip()
            try:
                val = int(raw)
            except (TypeError, ValueError):
                return self._json({"ok": False, "error": "interval 必须是整数"}, 400)
            if not 1 <= val <= 120:
                return self._json({"ok": False, "error": "interval 需在 1~120 分钟"}, 400)
            sched = cfg.setdefault("schedule", {})
            old = sched.get("interval_minutes")
            sched["interval_minutes"] = val
            cfg_path = BASE_DIR / "config.json"
            try:
                tmp = cfg_path.with_name("config.json.tmp")
                tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(cfg_path)
            except Exception as exc:                              # noqa: BLE001
                return self._json({"ok": False, "error": "写入 config.json 失败：%s" % exc}, 500)
            log.info("平台下发展厅巡检间隔：%s -> %s 分钟（下一轮生效）", old, val)
            return self._json({"ok": True, "old": old, "new": val,
                               "detail": "采集机巡检间隔 %s → %s 分钟，下一轮生效" % (old, val)})
        try:
            bot = _bot()
'''),
]


def main() -> int:
    text = SRC.read_text(encoding="utf-8")
    pending = [(l, o, w) for l, o, w in REPL if w not in text]
    if not pending:
        print("[SKIP] 本机侧改动均已应用")
        return 0
    shutil.copy2(SRC, SRC.with_name(SRC.name + ".bak-exhmerge-%d" % STAMP))
    print("[BAK] report_server.py.bak-exhmerge-%d" % STAMP)
    for label, old, new in pending:
        cnt = text.count(old)
        if cnt != 1:
            raise RuntimeError("[ABORT] %s 锚点命中 %d 次" % (label, cnt))
        text = text.replace(old, new, 1)
        print("[OK] %s" % label)
    ast.parse(text)
    SRC.write_text(text, encoding="utf-8")
    chk = SRC.read_text(encoding="utf-8")
    for key in ("/bot/config", "平台下发展厅巡检间隔", "config.json.tmp"):
        assert key in chk, "落盘校验失败：" + key
    print("[OK] ast + 落盘复读校验通过")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("[FAIL]", exc)
        sys.exit(1)
