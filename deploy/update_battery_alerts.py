# -*- coding: utf-8 -*-
"""把「整体健康度 Critical」类历史硬件异常改为警告（电池口径 2026-11-09）。"""
import json
import pymysql

cfg = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["database"]
kw = dict(host=cfg.get("host", "203.0.113.1"), port=int(cfg.get("port", 3306)),
          user=cfg.get("user"), password=cfg.get("password") or "",
          database=cfg.get("database") or cfg.get("name") or cfg.get("db"),
          charset="utf8mb4")
conn = pymysql.connect(**kw)
cur = conn.cursor()

WHERE = ("WHERE kind='hardware' AND level='critical' "
         "AND title LIKE '%整体健康度 Critical%'")

cur.execute("SELECT id, device_id, level, kind, title, status FROM alert_event " + WHERE)
before = cur.fetchall()
print("BEFORE:")
for r in before:
    print("  ", r)

cur.execute("UPDATE alert_event SET "
            "level='warning', "
            "kind='hardware_warn', "
            "title='硬件告警（Warning）：电池/CMOS 等未纳管部件导致整机健康度 Critical（按警告处理）', "
            "detail='电池/CMOS 等未纳管部件；用户口径 2026-11-09：不算异常，按警告处理' "
            + WHERE)
print("UPDATED rows:", cur.rowcount)
conn.commit()

cur.execute("""SELECT a.id, d.name, a.level, a.kind, a.status, a.title
               FROM alert_event a LEFT JOIN device d ON d.id=a.device_id
               WHERE a.kind='hardware_warn' AND a.title LIKE '%电池%'
               ORDER BY a.id DESC LIMIT 10""")
print("AFTER:")
for r in cur.fetchall():
    print("  ", r)

cur.execute("SELECT COUNT(*) FROM alert_event WHERE kind='hardware' AND level='critical' AND status='firing'")
print("remaining firing critical/hardware:", cur.fetchone()[0])
conn.close()
print("DONE")
