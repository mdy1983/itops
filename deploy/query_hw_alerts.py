# -*- coding: utf-8 -*-
"""查硬件告警历史记录（整体健康度 Critical）与两台设备的 device_id。"""
import json, sys
import pymysql

cfg = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["database"]
kw = dict(host=cfg.get("host", "203.0.113.1"),
          port=int(cfg.get("port", 3306)),
          user=cfg.get("user") or cfg.get("username"),
          password=cfg.get("password") or cfg.get("passwd") or "",
          database=cfg.get("name") or cfg.get("db") or cfg.get("database"),
          charset="utf8mb4")
print("db keys:", sorted(cfg.keys()), flush=True)
conn = pymysql.connect(**kw)
cur = conn.cursor()

print("\n=== 两台设备 ===", flush=True)
cur.execute("""SELECT id, domain, code, name, host FROM device
               WHERE host IN ('192.0.2.60','192.0.2.29')
                  OR name LIKE '%163.60%' OR code IN ('192.0.2.60','192.0.2.29')""")
for r in cur.fetchall():
    print("  ", r, flush=True)

print("\n=== 整体健康度 Critical 告警记录 ===", flush=True)
cur.execute("""SELECT a.id, a.device_id, d.name, d.host, a.level, a.kind, a.title,
                      a.status, a.started_at, a.resolved_at
               FROM alert_event a LEFT JOIN device d ON d.id=a.device_id
               WHERE a.title LIKE '%整体健康度 Critical%'
               ORDER BY a.id DESC LIMIT 30""")
for r in cur.fetchall():
    print("  ", r, flush=True)

print("\n=== 这两台所有 hardware 类告警汇总 ===", flush=True)
cur.execute("""SELECT a.level, a.kind, a.status, COUNT(*), MIN(a.started_at), MAX(a.started_at)
               FROM alert_event a JOIN device d ON d.id=a.device_id
               WHERE d.host IN ('192.0.2.60','192.0.2.29')
                 AND a.kind LIKE 'hardware%'
               GROUP BY a.level, a.kind, a.status""")
for r in cur.fetchall():
    print("  ", r, flush=True)
conn.close()
print("DONE", flush=True)
