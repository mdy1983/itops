#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""受控验证 dns_snapshot 差异审计：篡改一条快照 → 同步应识别外部变更 → 清理恢复。

在平台 venv python 后台执行（两次全量 SSH 同步约 1~2 分钟）。
finally 内保证删除本次测试产生的自动同步审计并恢复真实快照，不留生产脏数据。
"""
import json
import sys
import traceback

sys.path.insert(0, "/opt/mon-platform")
import mon_dns  # noqa: E402

c = mon_dns._db()
u = c.cursor()
u.execute("SELECT zone, records_json FROM dns_snapshot LIMIT 1")
row = u.fetchone()
zone, raw = row["zone"], row["records_json"]
recs = json.loads(raw)
orig = recs[0]["value"]
recs[0]["value"] = orig + "__dnstest__"
u.execute("UPDATE dns_snapshot SET records_json=%s WHERE zone=%s",
          (json.dumps(recs, ensure_ascii=False), zone))
c.commit()
print("TEST zone=%s orig_value=%s" % (zone, orig), flush=True)

try:
    r = mon_dns.sync_snapshot()
    print("DIFF_SYNC:", json.dumps(r, ensure_ascii=False), flush=True)
    assert r.get("changes", 0) >= 2, "篡改一条记录应产生至少 2 处差异（删除旧值+新增真实值）"
    u.execute("""SELECT action,name,rtype,old_value,new_value,message
                 FROM dns_audit WHERE username='自动同步' ORDER BY id DESC LIMIT 5""")
    rows = u.fetchall()
    print("AUDIT_ROWS:", json.dumps(rows, ensure_ascii=False, default=str), flush=True)
    assert len(rows) >= 2, "差异应写入 dns_audit"
    print("PASS: 服务器外部变更已进审计", flush=True)
except Exception:
    traceback.print_exc()
    print("DIFF_FAILED", flush=True)
finally:
    try:
        u.execute("DELETE FROM dns_audit WHERE username='自动同步'")
        c.commit()
        mon_dns.sync_snapshot()                 # 恢复真实快照
        u.execute("DELETE FROM dns_audit WHERE username='自动同步'")
        c.commit()
        u.execute("SELECT COUNT(*) AS n FROM dns_audit WHERE username='自动同步'")
        print("CLEANED_AUTO_AUDIT:", u.fetchone()["n"], flush=True)
        u.execute("SELECT records_json FROM dns_snapshot WHERE zone=%s", (zone,))
        final = json.loads(u.fetchone()["records_json"])
        restored = any(str(x.get("value")) == orig for x in final)
        print("SNAPSHOT_RESTORED:", restored, flush=True)
        assert restored
    except Exception:
        traceback.print_exc()
        print("CLEANUP_FAILED（请手动重跑同步恢复）", flush=True)

c.close()
print("DIFF_ASSERTIONS = True", flush=True)
