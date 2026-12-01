#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
平台侧：DNS 管理页每 6 小时同步服务器全量 zone 内容 + 差异审计。

为什么需要（2026-11-11 调研）
----------------------------
/dns 页面的记录与 named 状态本来就是每次请求实时 SSH 读 192.0.2.54，
但 dns_audit 只记录「通过平台网页做的增删改」，最近一条停在 2026-09-20。
服务器上被直接改过的记录，网页审计看不到 —— 这才是「网页不是最新」的实质。

改动（/opt/mon-platform）
1. mon_dns.py 新增 sync_snapshot() / last_sync()：
   - SSH 拉全部 master zone 记录，存 dns_snapshot 表（zone 主键，records_json）
   - 与上次快照对比，新增/删除/TTL 变更写入 dns_audit（username='自动同步'）
   - 首次运行只建快照、不逐条记审计（避免把现有全部记录当成外部新增刷屏）
2. app.py dns_view 顶部显示「🕒 上次同步（N 条）」+ 写权限者「🔄 立即同步」按钮
3. app.py 新增 POST /dns/sync（立即同步，需 dns 写权限）
4. tools/collect.py 新增 collect_dns()，纳入 run() 的 due 节流；
   间隔取 app_config.interval_dns（默认 360 分钟 = 6 小时，需在部署时插入）。

注意：DB 表 dns_snapshot 与 app_config.interval_dns 由部署命令用 venv python 单独初始化，
不在本文件内执行（本文件用系统 python3 跑，可能没有 pymysql）。

幂等：new 片段已存在即跳过；ast 校验 + 落盘复读；先备份。
"""
from __future__ import annotations

import ast
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("DNSPATCH_ROOT") or "/opt/mon-platform")
STAMP = int(time.time())
APP = ROOT / "app.py"
DN = ROOT / "mon_dns.py"
COLL = ROOT / "tools" / "collect.py"

# 末尾锚点含反斜杠转义，必须用 raw 字符串
SYNC_FN = r'''

# --------------------------------------------------------------------------
# 服务器内容定时快照（每 6 小时；网页「立即同步」也走这里）
# --------------------------------------------------------------------------
import pymysql as _pymysql

_DB = _CFG.get("database", {})


def _db():
    return _pymysql.connect(host=_DB.get("host", "203.0.113.1"),
                            port=int(_DB.get("port", 3306)),
                            user=_DB.get("user", ""), password=_DB.get("password", ""),
                            database=_DB.get("database", ""), charset="utf8mb4",
                            autocommit=True,
                            cursorclass=_pymysql.cursors.DictCursor)


def _ensure_snapshot_table():
    with _db() as c, c.cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS dns_snapshot (
            zone VARCHAR(128) NOT NULL PRIMARY KEY,
            records_json LONGTEXT NOT NULL,
            record_count INT NOT NULL DEFAULT 0,
            synced_at DATETIME NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='DNS 服务器 zone 记录快照'""")


def sync_snapshot() -> dict:
    """把 DNS 服务器全部 master zone 记录拉回平台存档，并对比上次快照记差异审计。

    首次运行只建快照、不记审计（避免把现有全部记录当成「外部新增」刷屏）。
    此后新增 / 删除 / TTL 变更写入 dns_audit（username='自动同步'）。
    """
    _ensure_snapshot_table()
    masters = [z for z in list_zones() if z.get("type") == "master" and z.get("file")]
    current = {}
    for z in masters:
        zn = z["zone"]
        current[zn] = zone_records(zn).get("records", []) or []

    with _db() as c, c.cursor() as cur:
        cur.execute("SELECT zone, records_json FROM dns_snapshot")
        prev = {}
        for r in cur.fetchall():
            try:
                prev[r["zone"]] = json.loads(r["records_json"])
            except Exception:
                prev[r["zone"]] = []
        first = not prev
        changes = []

        def _key(rec):
            return (str(rec.get("owner") or ""), str(rec.get("type") or ""),
                    str(rec.get("value") or ""))

        for zn, recs in current.items():
            old = prev.get(zn)
            if old is None:                      # 新 zone：只存快照，不逐条刷审计
                continue
            om, nm = {_key(r): r for r in old}, {_key(r): r for r in recs}
            for kk in sorted(nm.keys() - om.keys()):
                changes.append(("sync_add", zn, kk[0], kk[1], "", kk[2], "服务器外部新增"))
            for kk in sorted(om.keys() - nm.keys()):
                changes.append(("sync_del", zn, kk[0], kk[1], kk[2], "", "服务器外部删除"))
            for kk in sorted(nm.keys() & om.keys()):
                ot, nt = str(om[kk].get("ttl") or ""), str(nm[kk].get("ttl") or "")
                if ot != nt:
                    changes.append(("sync_update", zn, kk[0], kk[1], ot, nt,
                                    "TTL 由 %s 变为 %s" % (ot or "-", nt or "-")))

        for action, zn, name, rtype, oldv, newv, msg in changes:
            cur.execute("""INSERT INTO dns_audit
                           (username,zone,action,name,rtype,old_value,new_value,ok,message)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,1,%s)""",
                        ("自动同步", zn, action, name, rtype, oldv, newv, msg))
        keep = tuple(current.keys()) or ("__none__",)
        cur.execute("DELETE FROM dns_snapshot WHERE zone NOT IN %s" % (keep,))
        for zn, recs in current.items():
            cur.execute("""INSERT INTO dns_snapshot (zone,records_json,record_count,synced_at)
                           VALUES (%s,%s,%s,NOW())
                           ON DUPLICATE KEY UPDATE records_json=VALUES(records_json),
                           record_count=VALUES(record_count), synced_at=NOW()""",
                        (zn, json.dumps(recs, ensure_ascii=False), len(recs)))
        c.commit()
    return {"ok": True, "zones": len(current),
            "records": sum(len(v) for v in current.values()),
            "changes": len(changes), "first": first}


def last_sync() -> dict:
    """最后一次同步时间与记录总数（页面展示用）。"""
    try:
        with _db() as c, c.cursor() as cur:
            cur.execute("SELECT MAX(synced_at) t, SUM(record_count) n FROM dns_snapshot")
            r = cur.fetchone() or {}
            return {"at": r.get("t"), "records": int(r.get("n") or 0)}
    except Exception:
        return {"at": None, "records": 0}
'''

COLLECT_FN = '''# --------------------------------------------------------------------------
# DNS(BIND)：每 6 小时把服务器 zone 记录同步到平台快照，外部变更记审计
# --------------------------------------------------------------------------
def collect_dns():
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import mon_dns
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    r = mon_dns.sync_snapshot()
    print("[dns] 同步 %s 个 zone / %s 条记录，外部变更 %s 处"
          % (r.get("zones"), r.get("records"), r.get("changes")))
    _record_run("dns", started, r.get("zones", 0), 0,
                "记录 %s 条 / 外部变更 %s 处" % (r.get("records", 0), r.get("changes", 0)))


'''

REPL = [
    ("mon_dns.py", "追加 sync_snapshot / last_sync",
     '''def _q(s: str) -> str:
    """shell 单引号转义。"""
    return "'" + str(s or "").replace("'", "'\\\\''") + "'"
''',
     '''def _q(s: str) -> str:
    """shell 单引号转义。"""
    return "'" + str(s or "").replace("'", "'\\\\''") + "'"
''' + SYNC_FN),
    ("app.py", "页面显示同步时间与立即同步按钮",
     '''    body = f"""<h2>DNS 管理 <span class="muted" style="font-size:13px">BIND · {mon_dns.server_label()} · {st_pill}</span></h2>
''',
     '''    _sync = mon_dns.last_sync()
    sync_pill = (f"<span class='pill ok'>🕒 上次同步 {_e(str(_sync['at']))}"
                 f"（{_sync['records']} 条）</span>" if _sync.get("at")
                 else "<span class='pill'>🕒 尚未同步</span>")
    sync_btn = (f"<form method='post' action='/dns/sync' style='display:inline'>"
                f"<button type='submit' class='btn-sm'>🔄 立即同步</button></form>"
                if can_write("dns") else "")
    body = f"""<h2>DNS 管理 <span class="muted" style="font-size:13px">BIND · {mon_dns.server_label()} · {st_pill} · {sync_pill} {sync_btn}</span></h2>
'''),
    ("app.py", "新增 /dns/sync 路由",
     '''@app.route("/dns/query", methods=["POST"])
''',
     '''@app.route("/dns/sync", methods=["POST"])
@login_required
def dns_sync_now():
    """立即从 DNS 服务器同步全部 master zone 记录到快照，并记差异审计。"""
    if not can_write("dns"):
        abort(403)
    try:
        r = mon_dns.sync_snapshot()
        if r.get("first"):
            flash("首次同步完成：%d 个 zone / %d 条记录（已存档，未逐条记审计）"
                  % (r.get("zones", 0), r.get("records", 0)))
        else:
            flash("同步完成：%d 个 zone / %d 条记录，外部变更 %d 处（已记入变更审计）"
                  % (r.get("zones", 0), r.get("records", 0), r.get("changes", 0)))
    except Exception as e:                                      # noqa: BLE001
        flash("同步失败：%s" % str(e)[:200])
    return redirect(url_for("dns_view"))


@app.route("/dns/query", methods=["POST"])
'''),
    ("tools/collect.py", "新增 collect_dns()",
     '''# --------------------------------------------------------------------------
# 展厅大屏：超过设定时长没收到上报 → 判离线
''',
     COLLECT_FN + '''# --------------------------------------------------------------------------
# 展厅大屏：超过设定时长没收到上报 → 判离线
'''),
    ("tools/collect.py", "主循环接入 DNS 节流",
     '''    if mode in ("all", "exhibition"):
        try:
            run("exhibition", collect_exhibition, "exhibition")
        except Exception as e:
            print("[exhibition] 失败:", e)
''',
     '''    if mode in ("all", "exhibition"):
        try:
            run("exhibition", collect_exhibition, "exhibition")
        except Exception as e:
            print("[exhibition] 失败:", e)
    if mode in ("all", "dns"):
        try:
            run("dns", collect_dns, "dns")
        except Exception as e:
            print("[dns] 失败:", e)
'''),
]

PATHS = {"mon_dns.py": DN, "app.py": APP, "tools/collect.py": COLL}


def main() -> int:
    texts = {n: p.read_text(encoding="utf-8") for n, p in PATHS.items()}
    pending = []
    for n, l, o, w in REPL:
        if l == "追加 sync_snapshot / last_sync":
            if "def sync_snapshot()" in texts[n]:
                continue                       # 已追加过（可能来自早前版本），不重复追加
        elif w in texts[n]:
            continue
        pending.append((n, l, o, w))
    if not pending:
        print("[SKIP] DNS 同步补丁已全部应用")
        return 0
    for p in PATHS.values():
        shutil.copy2(p, p.with_name(p.name + ".bak-dnssync-%d" % STAMP))
    print("[BAK] mon_dns.py / app.py / collect.py 已备份 *.bak-dnssync-%d" % STAMP)
    for name, label, old, new in pending:
        cnt = texts[name].count(old)
        if cnt != 1:
            raise RuntimeError("[ABORT] %s / %s 锚点命中 %d 次" % (name, label, cnt))
        texts[name] = texts[name].replace(old, new, 1)
        print("[OK] %s :: %s" % (name, label))
    for n, s in texts.items():
        ast.parse(s)
        PATHS[n].write_text(s, encoding="utf-8")
    for n, key in (("mon_dns.py", "def sync_snapshot()"),
                   ("mon_dns.py", "def last_sync()"),
                   ("app.py", "action='/dns/sync'"),
                   ("app.py", "def dns_sync_now()"),
                   ("tools/collect.py", "def collect_dns()"),
                   ("tools/collect.py", 'run("dns", collect_dns, "dns")')):
        assert key in PATHS[n].read_text(encoding="utf-8"), "落盘校验失败: " + n
    print("[OK] ast + 落盘复读校验通过")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("[FAIL]", exc)
        sys.exit(1)
