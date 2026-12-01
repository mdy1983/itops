#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
巡检侧：人工确认/修复结果在「网页 + 钉钉」同时显示（沿用现有确认按钮，最小改动）。

缺口
----
1. shots/index.html 是静态文件，原本只在每轮巡检末尾 rebuild_index() 生成；
   钉钉点「确认无异常」后，网页要等下一轮（最长 5 分钟）才看到结果。
2. 首页「今日异常」时间线只有「告警中 / 已恢复」，没有「已人工确认」状态。
3. 钉钉确认/撤销通知虽有「处理结果」文字，但没有回到网页的链接。

改动
----
- report.py        首页时间线实时读 data/acks.json，显示「👌 已人工确认」
- report_server.py  /confirm 成功后立即 rebuild_index()，网页即时同步
- monitor_ack.py   确认/撤销的钉钉消息补「打开巡检总览查看处理结果」链接

不新增数据库字段/表单，不改告警触发与自动恢复逻辑。
幂等：count==1 校验 + ast + 落盘复读，先备份。
"""
from __future__ import annotations

import ast
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("ACKLOCAL_ROOT") or Path(__file__).resolve().parent.parent)
STAMP = int(time.time())
FILES = {n: ROOT / n for n in ("report.py", "report_server.py", "monitor_ack.py")}

REPL = [
    ("report.py", "今日异常标题 + acks 快照",
     '''    parts.append('<h2>今日异常（与钉钉推送同源）</h2>')
    evs = []
''',
     '''    parts.append('<h2>今日异常（与钉钉推送同源）</h2>')
    parts.append('<div class="meta">异常在网页与钉钉同时告警；钉钉点「确认无异常」后，'
                 '此处即时同步显示处理结果，无需等下一轮巡检。</div>')
    # 人工确认结果：实时读 acks.json（报表服务写、巡检只读）。
    # 不能只看 record.json 里的 acked 快照 —— 那要等下一轮巡检才会更新。
    try:
        import monitor_ack as _ack
        _acks_snapshot = _ack.load_acks()
        _ack_now = dt.datetime.now()
    except Exception:
        _ack = None
        _acks_snapshot = {}
    evs = []
'''),
    ("report.py", "今日异常状态列加已确认",
     '''        for ev in evs:
            label = detect.TYPE_LABEL.get(ev["kind"], ev["kind"])
            st = ('<span class="pill bad">🟡 告警中</span>' if ev["resolved"] is None
                  else f'<span class="pill ok">✅ 已恢复 {ev["resolved"]}</span>')
            link = (f'<a href="{_e(dir_map.get(ev["target"], ""))}/report.html">详情</a>'
''',
     '''        for ev in evs:
            label = detect.TYPE_LABEL.get(ev["kind"], ev["kind"])
            confirmed = False
            if _ack is not None:
                try:
                    confirmed = _ack.is_acked(ev["target"], ev["screen"], ev["kind"],
                                             _ack_now, _acks_snapshot)
                except Exception:
                    confirmed = False
            if ev["resolved"] is not None:
                # 已恢复 + 曾被人工确认：两种处理结果都要展示，不能互相覆盖
                st = (f'<span class="pill ok">✅ 已恢复 {ev["resolved"]}</span>'
                      + (' <span class="pill ok">👌 已人工确认</span>' if confirmed else ''))
            elif confirmed:
                st = '<span class="pill ok">👌 已人工确认（网页与钉钉已同步）</span>'
            else:
                st = '<span class="pill bad">🟡 告警中</span>'
            link = (f'<a href="{_e(dir_map.get(ev["target"], ""))}/report.html">详情</a>'
'''),
    ("report_server.py", "导入 report 模块",
     '''sys.path.insert(0, str(BASE_DIR))
import monitor_ack  # noqa: E402
''',
     '''sys.path.insert(0, str(BASE_DIR))
import monitor_ack  # noqa: E402
import report as reporting  # noqa: E402
'''),
    ("report_server.py", "/confirm 成功后即时重建首页",
     '''        log.info("确认接口 /confirm a=%s -> %s：%s", action, ok, message[:120])
        body = render_confirm_page(ok, message, action, cfg).encode("utf-8")
''',
     '''        log.info("确认接口 /confirm a=%s -> %s：%s", action, ok, message[:120])
        # 人工判断/确认后立刻重建首页：网页与钉钉同时显示处理结果，
        # 不用等下一轮巡检（index.html 原本只在每轮巡检末尾生成）。
        if ok:
            try:
                reporting.rebuild_index(SHOTS_DIR, cfg)
                log.info("确认后已即时重建报表首页 index.html")
            except Exception as exc:
                log.warning("重建报表首页失败（忽略，不影响确认结果）：%s", exc)
        body = render_confirm_page(ok, message, action, cfg).encode("utf-8")
'''),
    ("monitor_ack.py", "确认消息加网页链接",
     '''        f"**处理结果**：该告警已消除；同类异常在 **{hours} 小时**内不再发钉钉告警"
        f"（至 {until_txt}），期间仍会记录进网页报表。",
    ]
    btns = []
''',
     '''        f"**处理结果**：该告警已消除；同类异常在 **{hours} 小时**内不再发钉钉告警"
        f"（至 {until_txt}），期间仍会记录进网页报表。",
    ]
    if base_url:
        lines += ["", f"[👉 打开巡检总览查看处理结果]({base_url}/index.html)"]
    btns = []
'''),
    ("monitor_ack.py", "撤销消息加网页链接",
     '''                f"> 这些异常已恢复钉钉告警（若仍存在，下一轮巡检会重新告警）")
        if notify:
''',
     '''                f"> 这些异常已恢复钉钉告警（若仍存在，下一轮巡检会重新告警）")
        if base_url:
            text += f"\\n\\n[👉 打开巡检总览查看处理结果]({base_url}/index.html)"
        if notify:
'''),
    ("report.py", "首页原子写（并发重建不写坏文件）",
     '''    out = root / "index.html"
    out.write_text(_page("展厅大屏巡检总览", "".join(parts)), encoding="utf-8")
    return out
''',
     '''    out = root / "index.html"
    # /confirm 即时重建与巡检每轮重建可能并发：先写临时文件再原子替换，
    # 避免两个进程同时写同一个文件导致首页被截断 / 内容串在一起。
    tmp = root / "index.html.tmp"
    tmp.write_text(_page("展厅大屏巡检总览", "".join(parts)), encoding="utf-8")
    tmp.replace(out)
    return out
'''),
]


def main() -> int:
    texts = {n: p.read_text(encoding="utf-8") for n, p in FILES.items()}
    pending = [(n, l, o, w) for n, l, o, w in REPL if w not in texts[n]]
    if not pending:
        print("[SKIP] 所有改动均已应用")
        return 0

    for n, p in FILES.items():
        shutil.copy2(p, p.with_name(p.name + ".bak-ackresult-%d" % STAMP))
    print("[BAK] 三份源码已备份 *.bak-ackresult-%d" % STAMP)

    for name, label, old, new in pending:
        cnt = texts[name].count(old)
        if cnt != 1:
            raise RuntimeError("[ABORT] %s / %s 锚点命中 %d 次（应为 1）" % (name, label, cnt))
        texts[name] = texts[name].replace(old, new, 1)
        print("[OK] %s :: %s" % (name, label))

    for n, s in texts.items():
        ast.parse(s)
        FILES[n].write_text(s, encoding="utf-8")
    for n, key in (("report.py", "👌 已人工确认（网页与钉钉已同步）"),
                   ("report.py", "index.html.tmp"),
                   ("report_server.py", "reporting.rebuild_index(SHOTS_DIR, cfg)"),
                   ("monitor_ack.py", "打开巡检总览查看处理结果")):
        assert key in FILES[n].read_text(encoding="utf-8"), "落盘校验失败: " + n
    print("[OK] ast + 落盘复读校验通过")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("[FAIL]", exc)
        sys.exit(1)
