#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Nginx 每 6 小时自动同步验证（平台 venv python 执行）。"""
import sqlite3
import sys

sys.path.insert(0, "/opt/mon-platform")
sys.path.insert(0, "/opt/mon-platform/tools")

import app as A  # noqa: E402
import collect  # noqa: E402
import mon_nginx  # noqa: E402

print("=== 1. 节流间隔（应为 360 分钟 = 6 小时） ===")
ok, every, el = collect.due("nginx")
print("due('nginx') =", (ok, every, el))
assert every == 360, "间隔应读 app_config.interval_nginx=360，实际 %s" % every
print("PASS: 按 6 小时节流")

print("=== 2. 真实同步一次（ttl=0，强制检查远端清单） ===")
st = mon_nginx.sync_index(ttl=0)
print("sync_index =", {k: st.get(k) for k in
                       ("files", "indexed_lines", "changed", "removed", "ms", "indexed_at")})
assert st.get("files", 0) > 0, "索引应有文件"
print("PASS: 索引同步成功")

print("=== 3. 索引库元数据 ===")
con = sqlite3.connect("/opt/mon-platform/data/nginx_index.db")
con.row_factory = sqlite3.Row
meta = {r["k"]: r["v"] for r in con.execute("SELECT * FROM meta")}
n = con.execute("SELECT COUNT(*) FROM conf_file").fetchone()[0]
con.close()
print("meta =", meta, "| conf_file =", n)
assert meta.get("last_index_at"), "应记录上次索引时间"
assert n > 0
print("PASS: 索引库已更新")

print("=== 4. 页面与配置页 ===")
with A.app.test_client() as c:
    with c.session_transaction() as s:
        s["uid"] = 1                      # admin
    r = c.get("/nginx")
    html = r.get_data(as_text=True)
    print("GET /nginx status =", r.status_code)
    print("「自动同步」文案 =", "分钟自动同步" in html)
    assert r.status_code == 200
    assert "分钟自动同步" in html, "索引栏应显示自动同步间隔"
    rc = c.get("/config")
    ch = rc.get_data(as_text=True)
    print("配置页 interval_nginx 出现 =", ch.count("interval_nginx"))
    assert "interval_nginx" in ch, "配置页应显示 Nginx 配置同步间隔"
print("PASS: 页面与配置页均已展示")
print("ALL_ASSERTIONS = True")
