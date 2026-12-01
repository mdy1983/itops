# -*- coding: utf-8 -*-
"""验证滚动窗口：模拟"自 10-15 09:02(上次日报发送) 以来"能补回漏掉的操作。"""
import json, pymysql

cfg = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["database"]
conn = pymysql.connect(host=cfg["host"], port=cfg.get("port", 3306), user=cfg["user"],
                       password=cfg["password"], database=cfg["database"],
                       charset=cfg.get("charset", "utf8mb4"),
                       cursorclass=pymysql.cursors.DictCursor)
cur = conn.cursor()
cur.execute("""SELECT op, mac_fmt, name, DATE_FORMAT(created_at, '%%m-%%d %%H:%i') tm
               FROM mac_op_log WHERE created_at >= %s ORDER BY id""",
            ("2026-10-15 09:02:00",))
rows = cur.fetchall()
print("窗口内操作 %d 条（即修复后 10-16 早报会补显）：" % len(rows))
for r in rows:
    print("  ", dict(r))
conn.close()
print("DONE")
