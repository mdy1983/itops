# -*- coding: utf-8 -*-
"""最终验证：设备状态、告警记录、Prometheus 规则等级、bmc_up 数据。"""
import json, urllib.request
import pymysql

cfg = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["database"]
conn = pymysql.connect(host=cfg.get("host", "203.0.113.1"),
                       port=int(cfg.get("port", 3306)), user=cfg.get("user"),
                       password=cfg.get("password") or "",
                       database=cfg.get("database"), charset="utf8mb4")
cur = conn.cursor()
print("=== device_status 状态 ===")
cur.execute("""SELECT s.device_id, d.name, s.status, s.status_text, s.last_seen
               FROM device_status s JOIN device d ON d.id=s.device_id
               WHERE s.device_id IN (23,185)""")
for r in cur.fetchall():
    print("  ", r)
print("=== 两台 firing 告警 ===")
cur.execute("""SELECT id, device_id, level, kind, status, title FROM alert_event
               WHERE device_id IN (23,185) AND status='firing' ORDER BY id""")
for r in cur.fetchall():
    print("  ", r)
print("=== 全局残留 critical/hardware firing ===")
cur.execute("SELECT COUNT(*) FROM alert_event WHERE kind='hardware' AND level='critical' AND status='firing'")
print("  count =", cur.fetchone()[0])
conn.close()

def api(path):
    try:
        return json.load(urllib.request.urlopen("http://localhost:9090" + path, timeout=10))
    except Exception as e:
        return {"error": repr(e)}

q = api("/api/v1/query?query=bmc_up")
res = (q.get("data") or {}).get("result") or []
print("=== bmc_up 时序数 ===", len(res), q.get("error", ""))
print("=== Prometheus 活跃告警 BmcHardware* ===")
a = api("/api/v1/alerts")
for x in (a.get("data") or {}).get("alerts", []):
    nm = (x.get("labels") or {}).get("alertname", "")
    if nm.startswith("BmcHardware"):
        print("  ", nm, "severity=", (x.get("labels") or {}).get("severity"),
              "ip=", (x.get("labels") or {}).get("ip"),
              "state=", x.get("state"))
print("DONE")
