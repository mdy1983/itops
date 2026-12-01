#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""平台侧合并后验证（在 161.200 执行）：配置页只剩一项 + 采集节流真正生效。"""
import json
import sys

sys.path.insert(0, "/opt/mon-platform")
sys.path.insert(0, "/opt/mon-platform/tools")

import pymysql  # noqa: E402

CFG = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))
DB = CFG["database"]

print("=== 1. 配置页只显示一个展厅间隔 ===")
k = pymysql.connect(host=DB["host"], port=int(DB.get("port", 3306)),
                    user=DB["user"], password=DB["password"], database=DB["database"],
                    charset="utf8mb4")
u = k.cursor()
u.execute("SHOW TABLES LIKE '%user%'")
tabs = [r[0] for r in u.fetchall()]
admin_id = None
for t in tabs:
    try:
        u.execute("SELECT id FROM `%s` WHERE username='admin' LIMIT 1" % t)
        r = u.fetchone()
        if r:
            admin_id = r[0]
            print("用户表 =", t, "admin id =", admin_id)
            break
    except Exception:
        continue
k.close()
assert admin_id, "找不到 admin 用户"

import app as A  # noqa: E402

with A.app.test_client() as c:
    with c.session_transaction() as s:
        s["uid"] = admin_id
    r = c.get("/config")
    html = r.get_data(as_text=True)
    print("GET /config status =", r.status_code)
    print("interval_exhibition 出现次数 =", html.count("interval_exhibition"))
    print("exh_interval_minutes 出现次数 =", html.count("exh_interval_minutes"))
    print("新说明 =", "只保留一项" in html)
    assert r.status_code == 200, "配置页应可访问"
    assert html.count("interval_exhibition") == 0, "被合并的键不应再出现在页面"
    assert html.count("exh_interval_minutes") >= 1, "唯一入口应存在"
    assert "只保留一项" in html
print("PASS: 配置页只剩「展厅大屏巡检间隔」一项")

print("=== 2. interval_exhibition 对展厅采集真正生效 ===")
import collect  # noqa: E402

print("采集前 due =", collect.due("exhibition"))
collect.collect_exhibition()                 # 写一条采集器自己的 collect_run
due_after = collect.due("exhibition")
print("采集后 due =", due_after)
ok, every, el = due_after
assert every == 10, "间隔应读 app_config=10，实际 %s" % every
assert ok is False, "刚采集过应被节流"
assert el is not None and el < 5, "节流时间应来自采集器记录而非逐屏上报，实际 %s" % el
print("PASS: due 按 10 分钟节流，且未被上报记录污染")

print("ALL_ASSERTIONS = True")
