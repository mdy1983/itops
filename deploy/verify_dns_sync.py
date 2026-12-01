#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DNS 同步快速验证（平台 venv python）：同步时间、页面按钮、节流间隔。"""
import sys

sys.path.insert(0, "/opt/mon-platform")
sys.path.insert(0, "/opt/mon-platform/tools")

import app as A  # noqa: E402
import collect  # noqa: E402
import mon_dns  # noqa: E402

print("=== 1. 快照与上次同步时间 ===")
last = mon_dns.last_sync()
print("last_sync =", last)
assert last.get("at") and last.get("records", 0) > 0

print("=== 2. 配置页/页面展示 ===")
with A.app.test_client() as c:
    with c.session_transaction() as s:
        s["uid"] = 1                       # admin
    r = c.get("/dns")
    html = r.get_data(as_text=True)
    print("GET /dns status =", r.status_code)
    print("「上次同步」出现 =", "上次同步" in html)
    print("「立即同步」按钮 =", "/dns/sync" in html)
    assert r.status_code == 200
    assert "上次同步" in html, "页面应显示上次同步时间"
    assert "/dns/sync" in html, "写权限者应看到立即同步按钮"
    rc = c.get("/config")
    ch = rc.get_data(as_text=True)
    print("配置页 interval_dns 出现 =", ch.count("interval_dns"))
    assert "interval_dns" in ch, "配置页应显示 DNS 同步间隔"
print("PASS: 页面显示同步状态 + 立即同步按钮")

print("=== 3. 节流间隔（应为 360 分钟 = 6 小时） ===")
ok, every, el = collect.due("dns")
print("due('dns') =", (ok, every, el))
assert every == 360, "间隔应读取 app_config.interval_dns=360"
print("PASS: 按 6 小时节流")
print("QUICK_ASSERTIONS = True")
