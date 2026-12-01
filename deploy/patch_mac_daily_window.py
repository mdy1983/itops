# -*- coding: utf-8 -*-
"""修复 MAC 登记日报漏报白天操作的问题：
统计窗口由"当天00:00(CURDATE)"改为"自昨日日报以来(按上次发送时间 mac_daily_last_ts 滚动)"，
使 09:00 之后录入的操作进入第二天早上的日报。标签同步改为"自昨日日报以来"。
备份 + 逐条计数校验(=1) + ast.parse。"""
import shutil, time, ast, sys

P = "/opt/mon-platform/tools/collect.py"
bak = "%s.bak-dailywin-%d" % (P, int(time.time()))
shutil.copy(P, bak)
src = open(P, encoding="utf-8").read()

edits = []

# A) 读上次发送时间 + 计算截取点 cutoff（无则回溯1天）
edits.append((
'''        cur.execute("SELECT v FROM app_config WHERE k='mac_daily_last'")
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
        cutoff = last_ts or (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")''',
"读上次发送时间/cutoff"))

# B) 操作明细改按 cutoff 截取（并显示 月-日 时:分）
edits.append((
'''        cur.execute("SELECT op, mac_fmt, name, summary, pushed, by_user, "
                    "DATE_FORMAT(created_at, '%H:%i') AS tm FROM mac_op_log "
                    "WHERE created_at >= CURDATE() ORDER BY id")
        ops = cur.fetchall()''',
'''        cur.execute("SELECT op, mac_fmt, name, summary, pushed, by_user, "
                    "DATE_FORMAT(created_at, '%%m-%%d %%H:%i') AS tm FROM mac_op_log "
                    "WHERE created_at >= %s ORDER BY id", (cutoff,))
        ops = cur.fetchall()''',
"操作按 cutoff 截取"))

# C) 统计标签
edits.append((
'''    md.append("**统计**：登记共 **%s** 条 ｜ 今日新增 %s · 修改 %s · 删除 %s ｜ 转手冲突 %s"''',
'''    md.append("**统计**：登记共 **%s** 条 ｜ 自昨日日报以来 新增 %s · 修改 %s · 删除 %s ｜ 转手冲突 %s"''',
"统计标签"))

# D) 明细标题
edits.append((
'''        md.append("**今日操作明细**（%d 条）：" % len(ops))''',
'''        md.append("**操作明细**（自昨日日报以来，%d 条）：" % len(ops))''',
"明细标题"))

# E) 无操作提示
edits.append((
'''        md.append("今日暂无登记操作。")''',
'''        md.append("自昨日日报以来暂无登记操作。")''',
"无操作提示"))

# F) 发送成功后记 mac_daily_last_ts = 本次发送时间
edits.append((
'''        with conn() as c, c.cursor() as cur:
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
                        (now.strftime("%Y-%m-%d %H:%M:%S"),))''',
"记 last_ts"))

for old, new, desc in edits:
    n = src.count(old)
    if n != 1:
        print("ABORT: [%s] 匹配 %d 处(期望1)，未写入" % (desc, n))
        sys.exit(1)
    src = src.replace(old, new)

ast.parse(src)
open(P, "w", encoding="utf-8").write(src)
ast.parse(open(P, encoding="utf-8").read())
chk = open(P, encoding="utf-8").read()
print("cutoff 逻辑:", "cutoff = last_ts or" in chk)
print("按 cutoff 截取:", "WHERE created_at >= %s ORDER BY id\", (cutoff,)" in chk)
print("记 last_ts:", "'mac_daily_last_ts'" in chk)
print("标签:", "自昨日日报以来 新增" in chk)
print("backup:", bak)
print("DONE")
