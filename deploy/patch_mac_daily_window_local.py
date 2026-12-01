# -*- coding: utf-8 -*-
"""把"MAC 日报滚动窗口(自昨日日报以来)"改动同步到本地 collect.py 副本（防回灌）。
DATE_FORMAT 用已修正的 %%H:%%i。"""
import ast, os

paths = [
    r"C:\ITops\mon-platform\tools\collect.py",
    r"C:\Users\YOUR_USER\WorkBuddy\统一监控平台\deploy\mon-platform\tools\collect.py",
]

edits = [
    ('''        cur.execute("SELECT v FROM app_config WHERE k='mac_daily_last'")
        row = cur.fetchone()
        if row and str(row.get("v") or "") >= today:
            return''',
     '''        cur.execute("SELECT v FROM app_config WHERE k='mac_daily_last'")
        row = cur.fetchone()
        if row and str(row.get("v") or "") >= today:
            return
        cur.execute("SELECT v FROM app_config WHERE k='mac_daily_last_ts'")
        _rts = cur.fetchone()
        last_ts = str(_rts.get("v") or "") if _rts else ""
        cutoff = last_ts or (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")''', "cutoff"),
    ('''        cur.execute("SELECT op, mac_fmt, name, summary, pushed, by_user, "
                    "DATE_FORMAT(created_at, '%H:%i') AS tm FROM mac_op_log "
                    "WHERE created_at >= CURDATE() ORDER BY id")
        ops = cur.fetchall()''',
     '''        cur.execute("SELECT op, mac_fmt, name, summary, pushed, by_user, "
                    "DATE_FORMAT(created_at, '%%m-%%d %%H:%%i') AS tm FROM mac_op_log "
                    "WHERE created_at >= %s ORDER BY id", (cutoff,))
        ops = cur.fetchall()''', "ops window"),
    ('''    md.append("**统计**：登记共 **%s** 条 ｜ 今日新增 %s · 修改 %s · 删除 %s ｜ 转手冲突 %s"''',
     '''    md.append("**统计**：登记共 **%s** 条 ｜ 自昨日日报以来 新增 %s · 修改 %s · 删除 %s ｜ 转手冲突 %s"''', "label1"),
    ('''        md.append("**今日操作明细**（%d 条）：" % len(ops))''',
     '''        md.append("**操作明细**（自昨日日报以来，%d 条）：" % len(ops))''', "label2"),
    ('''        md.append("今日暂无登记操作。")''',
     '''        md.append("自昨日日报以来暂无登记操作。")''', "label3"),
    ('''        with conn() as c, c.cursor() as cur:
            cur.execute("INSERT INTO app_config (k, v, grp, label) VALUES "
                        "('mac_daily_last', %s, 'legacy', 'MAC 日报上次发送日') "
                        "ON DUPLICATE KEY UPDATE v=VALUES(v)", (today,))''',
     '''        with conn() as c, c.cursor() as cur:
            cur.execute("INSERT INTO app_config (k, v, grp, label) VALUES "
                        "('mac_daily_last', %s, 'legacy', 'MAC 日报上次发送日') "
                        "ON DUPLICATE KEY UPDATE v=VALUES(v)", (today,))
            cur.execute("INSERT INTO app_config (k, v, grp, label) VALUES "
                        "('mac_daily_last_ts', %s, 'legacy', 'MAC 日报上次发送时间') "
                        "ON DUPLICATE KEY UPDATE v=VALUES(v)",
                        (now.strftime("%Y-%m-%d %H:%M:%S"),))''', "last_ts"),
]

for p in paths:
    if not os.path.exists(p):
        print("SKIP(不存在):", p); continue
    src = open(p, encoding="utf-8").read()
    ok = True
    for old, new, desc in edits:
        n = src.count(old)
        if n != 1:
            print("ABORT %s [%s] 匹配%d" % (p, desc, n)); ok = False; break
        src = src.replace(old, new)
    if not ok:
        continue
    ast.parse(src)
    open(p, "w", encoding="utf-8").write(src)
    print("OK:", p)
