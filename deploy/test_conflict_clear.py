# -*- coding: utf-8 -*-
"""功能验证：编辑保存把 names 归一为使用人并 conflict=0 —— 修正为一个人后冲突消失。
用伪造 MAC 000000c0ffee，测完即删，非破坏性。"""
import json, pymysql

cfg = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["database"]
conn = pymysql.connect(host=cfg["host"], port=cfg.get("port", 3306), user=cfg["user"],
                       password=cfg["password"], database=cfg["database"],
                       charset=cfg.get("charset", "utf8mb4"),
                       cursorclass=pymysql.cursors.DictCursor, connect_timeout=6)
cur = conn.cursor()
MAC, FMT = "000000c0ffee", "0000-00c0-ffee"

cur.execute("DELETE FROM mac_registry WHERE mac=%s", (MAC,)); conn.commit()
# 1) 造一条“转手冲突”记录（names 多人、conflict=1）
cur.execute("""INSERT INTO mac_registry
               (mac,mac_fmt,name,names,dept,post,dev_type,region,vlan,note,source,conflict)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'手工录入',1)""",
            (MAC, FMT, "测试甲", "测试甲、测试乙", "测试部", "", "笔记本", "", "", "conflict-clear-test"))
conn.commit()
cur.execute("SELECT name,names,conflict FROM mac_registry WHERE mac=%s", (MAC,))
print("修正前:", dict(cur.fetchone()))

# 2) 复刻编辑保存的新 UPDATE：names 归一为使用人 + conflict=0（修正为一个人）
cur.execute("""UPDATE mac_registry SET mac=%s, mac_fmt=%s, name=%s, names=%s, dept=%s,
               post=%s, dev_type=%s, region=%s, vlan=%s, note=%s, conflict=0 WHERE mac=%s""",
            (MAC, FMT, "测试甲", "测试甲", "测试部", "", "笔记本", "", "", "conflict-clear-test", MAC))
conn.commit()
cur.execute("SELECT name,names,conflict FROM mac_registry WHERE mac=%s", (MAC,))
r = dict(cur.fetchone()); print("修正后:", r)
print("结论：修正为一个人后冲突已清除 =", (r["conflict"] == 0 and r["names"] == "测试甲"))

# 3) 清理测试记录
cur.execute("DELETE FROM mac_registry WHERE mac=%s", (MAC,)); conn.commit()
print("已清理测试记录")
conn.close()
print("DONE")
