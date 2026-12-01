# -*- coding: utf-8 -*-
"""紧急修复：collect.py 里 DATE_FORMAT 的 %i 未双写成 %%i（pymysql 参数化会崩）。
并验证滚动窗口能补回 10-15 白天漏掉的操作（用原始 created_at，避开 % 格式化问题）。"""
import json, pymysql, ast, sys

P = "/opt/mon-platform/tools/collect.py"
src = open(P, encoding="utf-8").read()
old = "DATE_FORMAT(created_at, '%%m-%%d %%H:%i')"
new = "DATE_FORMAT(created_at, '%%m-%%d %%H:%%i')"
n = src.count(old)
if n != 1:
    print("ABORT fix: 匹配 %d" % n); sys.exit(1)
src = src.replace(old, new)
ast.parse(src)
open(P, "w", encoding="utf-8").write(src)
print("collect.py 已修复 %i -> %%i；现含 %%H:%%i =", "%%H:%%i" in open(P, encoding="utf-8").read())

cfg = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["database"]
conn = pymysql.connect(host=cfg["host"], port=cfg.get("port", 3306), user=cfg["user"],
                       password=cfg["password"], database=cfg["database"],
                       charset=cfg.get("charset", "utf8mb4"),
                       cursorclass=pymysql.cursors.DictCursor)
cur = conn.cursor()
cur.execute("SELECT op,mac_fmt,name,created_at FROM mac_op_log "
            "WHERE created_at >= %s ORDER BY id", ("2026-10-15 09:02:00",))
rows = cur.fetchall()
print("模拟『自 10-15 09:02 上次日报以来』窗口内操作 %d 条（修复后 10-16 早报会补显）：" % len(rows))
for r in rows:
    print("   %-3s %s %s %s" % (r["op"], r["mac_fmt"], r["name"], r["created_at"].strftime("%m-%d %H:%M")))
conn.close()
print("DONE")
