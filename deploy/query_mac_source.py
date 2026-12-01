# -*- coding: utf-8 -*-
"""确认新增无线 MAC 的来源(Excel导入 vs 手工) 及 mac_op_log 情况。"""
import json, pymysql

cfg = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["database"]
conn = pymysql.connect(host=cfg["host"], port=cfg.get("port", 3306), user=cfg["user"],
                       password=cfg["password"], database=cfg["database"],
                       charset=cfg.get("charset", "utf8mb4"),
                       cursorclass=pymysql.cursors.DictCursor)
cur = conn.cursor()

print("=== 最新 6 条无线 MAC（来源/时间）===")
cur.execute("SELECT mac_fmt,name,source,updated_at FROM mac_registry "
            "WHERE region='无线' ORDER BY updated_at DESC LIMIT 6")
for r in cur.fetchall():
    print(" ", dict(r))

print("=== 10-15 / 10-16 的 mac_op_log 操作数 ===")
for d in ("2026-10-15", "2026-10-16"):
    cur.execute("SELECT COUNT(*) c FROM mac_op_log WHERE DATE(created_at)=%s", (d,))
    print(" ", d, "->", cur.fetchone()["c"], "条")

print("=== mac_op_log 最近 6 条 ===")
cur.execute("SELECT op,mac_fmt,name,created_at FROM mac_op_log ORDER BY id DESC LIMIT 6")
for r in cur.fetchall():
    print(" ", dict(r))
conn.close()
print("DONE")
