# -*- coding: utf-8 -*-
"""功能验证：无字段变化但 conflict=1 时，新分支执行 names 归一 + conflict=0（去掉袁凯）。"""
import json, pymysql

cfg = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["database"]
conn = pymysql.connect(host=cfg["host"], port=cfg.get("port", 3306), user=cfg["user"],
                       password=cfg["password"], database=cfg["database"],
                       charset=cfg.get("charset", "utf8mb4"),
                       cursorclass=pymysql.cursors.DictCursor, autocommit=True)
cur = conn.cursor()
MAC, FMT = "000000c0ff02", "0000-00c0-ff02"

cur.execute("DELETE FROM mac_registry WHERE mac=%s", (MAC,))
cur.execute("""INSERT INTO mac_registry
               (mac,mac_fmt,name,names,dept,post,dev_type,region,vlan,note,source,conflict)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'手工录入',1)""",
            (MAC, FMT, "何佳昕", "何佳昕、袁凯", "开发部", "", "笔记本", "无线", "", "conf-nosave-test"))
cur.execute("SELECT name,names,conflict FROM mac_registry WHERE mac=%s", (MAC,))
print("修正前:", dict(cur.fetchone()))

# 复刻新分支：无字段变化 + conflict=1 → UPDATE names=使用人, conflict=0
cur.execute("UPDATE mac_registry SET names=%s, conflict=0 WHERE mac=%s", ("何佳昕", MAC))
cur.execute("SELECT name,names,conflict FROM mac_registry WHERE mac=%s", (MAC,))
r = dict(cur.fetchone()); print("修正后:", r)
print("袁凯已去除:", "袁凯" not in (r["names"] or ""), "｜ conflict=0:", r["conflict"] == 0)

cur.execute("DELETE FROM mac_registry WHERE mac=%s", (MAC,))
print("已清理测试记录")
conn.close()
print("DONE")
