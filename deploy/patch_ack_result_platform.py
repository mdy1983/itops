#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
平台侧：补齐「钉钉按钮确认 → 群里回显处理结果」+ 网页/机器人双通道闭环。

改动（161.200 /opt/mon-platform）
1. conf/config.json: alert_push.notify_on_confirm false -> true
   （mon_alert.NOTIFY_ON_CONFIRM 是模块级常量，需重启 mon-platform 生效）
2. mon_alert.notify_confirmed(): 消息补「处理结果」与告警中心链接，
   让机器人在群里显示与网页告警中心一致的结论（status=acked / acked_by / acked_at）。

不改：告警生成与推送逻辑（push_pending 已同时写网页 + 推机器人）、
      网页 /alerts/ack 的单条/批量确认（已固定 notify=true / 复选框默认勾选）、
      exhibition 域跳过平台推送（避免与展厅巡检机器人重复告警）。

幂等：count==1 校验 + json/ast 校验 + 落盘复读，先备份。
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("ACKPATCH_ROOT") or "/opt/mon-platform")
CFG = ROOT / "conf" / "config.json"
MA = ROOT / "mon_alert.py"
STAMP = int(time.time())

OLD_FN = '''def notify_confirmed(a: dict, by: str = "钉钉按钮") -> bool:
    """机器人点确认后回群里发一条「已人工确认」（默认关闭，见 notify_on_confirm）。"""
    if not NOTIFY_ON_CONFIRM:
        return False
    ok, _ = send_markdown(
        "👌 已人工确认｜%s" % (a.get("title") or ""),
        ("### 👌 **已人工确认（%s）**\\n\\n"
         "- **对象**：%s\\n"
         "- **告警**：%s\\n"
         "- **告警时间**：%s\\n"
         "- **确认时间**：%s\\n"
         "\\n网站告警中心已同步显示「已确认」。\\n"
         % (by, a.get("dev_name") or "-", a.get("title") or "-",
            a.get("started_at") or "-", time.strftime("%Y-%m-%d %H:%M:%S"))))
    return ok
'''

NEW_FN = r'''def notify_confirmed(a: dict, by: str = "钉钉按钮") -> bool:
    """机器人点确认后，把「人工处理结果」同步回显到钉钉群。

    与网页告警中心共用同一张 alert_event：确认写 status='acked' +
    acked_by/acked_at，网页显示「👌 已确认」；这里在群里发同一结论，
    并给出告警中心链接，保证「网页 + 机器人」两边同时看到处理结果。
    开关：conf/config.json → alert_push.notify_on_confirm。
    """
    if not NOTIFY_ON_CONFIRM:
        return False
    link = (PLATFORM_URL + "/alerts") if PLATFORM_URL else ""
    lines = [
        "### 👌 **已人工确认（%s）**" % by,
        "",
        "- **对象**：%s" % (a.get("dev_name") or "-"),
        "- **告警**：%s" % (a.get("title") or "-"),
        "- **告警时间**：%s" % (a.get("started_at") or "-"),
        "- **确认时间**：%s" % time.strftime("%Y-%m-%d %H:%M:%S"),
        "- **处理结果**：已人工判断并处理；网页告警中心同步显示「👌 已确认」，"
        "机器人不再重复推送该告警。",
    ]
    if link:
        lines += ["", "[👉 打开告警中心查看处理结果](%s)" % link]
    else:
        lines += ["", "网页告警中心已同步显示「已确认」。"]
    ok, _ = send_markdown("👌 已人工确认｜%s" % (a.get("title") or ""), "\n".join(lines))
    return ok
'''


def main() -> int:
    # ---- 1. 打开 notify_on_confirm ----
    ctext = CFG.read_text(encoding="utf-8")
    if '"notify_on_confirm": true' in ctext:
        print("[SKIP] config 已是 notify_on_confirm=true")
    else:
        old = '"notify_on_confirm": false'
        if ctext.count(old) != 1:
            raise RuntimeError("[ABORT] config 锚点命中 %d 次" % ctext.count(old))
        shutil.copy2(CFG, CFG.with_name(CFG.name + ".bak-ackresult-%d" % STAMP))
        ctext = ctext.replace(old, '"notify_on_confirm": true', 1)
        obj = json.loads(ctext)                       # 语法校验
        assert obj["alert_push"]["notify_on_confirm"] is True
        CFG.write_text(ctext, encoding="utf-8")
        assert '"notify_on_confirm": true' in CFG.read_text(encoding="utf-8")
        print("[OK] conf/config.json notify_on_confirm -> true (已备份)")

    # ---- 2. notify_confirmed 文案 ----
    mtext = MA.read_text(encoding="utf-8")
    if "**处理结果**：已人工判断并处理" in mtext:
        print("[SKIP] mon_alert.notify_confirmed 已改造")
        return 0
    if mtext.count(OLD_FN) != 1:
        raise RuntimeError("[ABORT] notify_confirmed 原文命中 %d 次" % mtext.count(OLD_FN))
    shutil.copy2(MA, MA.with_name(MA.name + ".bak-ackresult-%d" % STAMP))
    mtext = mtext.replace(OLD_FN, NEW_FN, 1)
    ast.parse(mtext)
    MA.write_text(mtext, encoding="utf-8")
    chk = MA.read_text(encoding="utf-8")
    for key in ("**处理结果**：已人工判断并处理", "打开告警中心查看处理结果",
                "PLATFORM_URL + \"/alerts\""):
        assert key in chk, "落盘校验失败：" + key
    print("[OK] mon_alert.notify_confirmed 已加处理结果+链接 (已备份, ast 通过)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("[FAIL]", exc)
        sys.exit(1)
