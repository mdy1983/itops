# -*- coding: utf-8 -*-
"""精确定位 10-15/10-16 的无线 MAC 来源 与 op_log 明细(含时间)，判定未上日报原因。"""
import json, pymysql

cfg = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["database"]
conn = pymysql.connect(host=cfg["host"], port=cfg.get("port", 3306), user=cfg["user"],
                       password=cfg["password"], database=cfg["database"],
                       charset=cfg.get("charset", "utf8mb4"),
                       cursorclass=pymysql.cursors.DictCursor)
cur = conn.cursor()

print("=== 10-15/10-16 当天更新过的无线 MAC ===")
cur.execute("""SELECT mac_fmt,name,source,updated_at FROM mac_registry
               WHERE region='无线' AND DATE(updated_at) IN ('2026-10-15','2026-10-16')
               ORDER BY updated_at""")
for r in cur.fetchall():
    print(" ", dict(r))

print("=== 10-15/10-16 的 mac_op_log 明细(含时间) ===")
cur.execute("""SELECT op,mac_fmt,name,created_at FROM mac_op_log
               WHERE DATE(created_at) IN ('2026-10-15','2026-10-16') ORDER BY created_at""")
for r in cur.fetchall():
    print(" ", dict(r))

print("=== 日报发送标记(app_config 里 daily 相关) ===")
cur.execute("SELECT k,v FROM app_config WHERE k LIKE '%mac%' OR k LIKE '%daily%' OR k LIKE '%report%'")
for r in cur.fetchall():
    print(" ", dict(r))
conn.close()
print("DONE")
