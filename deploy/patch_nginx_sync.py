#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
平台侧：Nginx 配置索引每 6 小时后台自动同步（避免没人打开页面时索引一直不更新）。

调研结论（2026-11-11）
----------------------
/nginx 页的 FTS5 索引靠 mon_nginx.sync_index() 增量同步，但：
  - INDEX_TTL 默认仅 30 秒（只用于页面请求的「未连远端」跳过判断）；
  - **只有打开 /nginx 页面才会触发**，无人访问时索引停滞。
  截图里「上次索引 15:06:52 / 本次同步 1 个变更文件」正是打开页面时触发的。

改动（/opt/mon-platform）
1. tools/collect.py 新增 collect_nginx()：调用 mon_nginx.sync_index(ttl=0)
   （后台调度本身已按 interval_nginx 节流，ttl=0 强制真正检查远端清单），
   纳入 run() 的 due 节流。
2. app.py /nginx 页索引说明补「· 每 N 分钟自动同步」（N 读 app_config.interval_nginx）。
3. app_config 新增 interval_nginx=360（grp=interval，配置页可见可改）—— 由部署命令单独插入。

页面原有的「♻️ 重建索引」（全量 force）与「上次索引」显示保留不变。
mon_nginx.py 无需改动（sync_index 已支持 ttl 参数与增量对比 mtime/size）。

幂等：new 片段已存在即跳过；ast 校验 + 落盘复读；先备份。
"""
from __future__ import annotations

import ast
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("NGXPATCH_ROOT") or "/opt/mon-platform")
STAMP = int(time.time())
APP = ROOT / "app.py"
COLL = ROOT / "tools" / "collect.py"

COLLECT_FN = '''# --------------------------------------------------------------------------
# Nginx：每 6 小时把远端配置清单/内容增量同步进本机 FTS5 索引
# --------------------------------------------------------------------------
def collect_nginx():
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import mon_nginx
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 后台调度已由 due(interval_nginx) 节流，这里 ttl=0 跳过页面级 30s 判断，
    # 保证到点一定真正检查远端清单（只拉 size/mtime 变化的文件内容）。
    st = mon_nginx.sync_index(ttl=0)
    print("[nginx] 索引 %s 个文件 / %s 行，本次变更 %s 个（%s ms）"
          % (st.get("files"), st.get("indexed_lines"), st.get("changed"), st.get("ms")))
    _record_run("nginx", started, st.get("files", 0), 0,
                "行 %s / 变更 %s" % (st.get("indexed_lines", 0), st.get("changed", 0)))


'''

REPL = [
    ("tools/collect.py", "新增 collect_nginx()",
     '''# --------------------------------------------------------------------------
# DNS(BIND)：每 6 小时把服务器 zone 记录同步到平台快照，外部变更记审计
# --------------------------------------------------------------------------
def collect_dns():
''',
     COLLECT_FN + '''# --------------------------------------------------------------------------
# DNS(BIND)：每 6 小时把服务器 zone 记录同步到平台快照，外部变更记审计
# --------------------------------------------------------------------------
def collect_dns():
'''),
    ("tools/collect.py", "主循环接入 Nginx 节流",
     '''    if mode in ("all", "dns"):
        try:
            run("dns", collect_dns, "dns")
        except Exception as e:
            print("[dns] 失败:", e)
''',
     '''    if mode in ("all", "dns"):
        try:
            run("dns", collect_dns, "dns")
        except Exception as e:
            print("[dns] 失败:", e)
    if mode in ("all", "nginx"):
        try:
            run("nginx", collect_nginx, "nginx")
        except Exception as e:
            print("[nginx] 失败:", e)
'''),
    ("app.py", "索引说明显示自动同步间隔",
     '''    if idx.get("skipped"):
        idx_txt = "索引已是最新（%d ms，未连远端）" % idx.get("ms", 0)
''',
     '''    _ng_iv = int(conf().get("interval_nginx", 360) or 360)
    if idx.get("skipped"):
        idx_txt = "索引已是最新（%d ms，未连远端）" % idx.get("ms", 0)
'''),
    ("app.py", "索引栏追加自动同步文案",
     '''        "<div class='ngindex'>索引：%d 个文件 / %d 行 / %.1f KB · 上次索引 %s · %s"
        "%s</div>") % (
        _e(q), dir_opts, " checked" if qre else "", "",
        idx.get("files", 0), idx.get("indexed_lines", 0),
        idx.get("bytes", 0) / 1024.0, _e(idx.get("indexed_at") or "-"), idx_txt,
''',
     '''        "<div class='ngindex'>索引：%d 个文件 / %d 行 / %.1f KB · 上次索引 %s · %s"
        " · 每 %s 分钟自动同步%s</div>") % (
        _e(q), dir_opts, " checked" if qre else "", "",
        idx.get("files", 0), idx.get("indexed_lines", 0),
        idx.get("bytes", 0) / 1024.0, _e(idx.get("indexed_at") or "-"), idx_txt,
        _ng_iv,
'''),
]

PATHS = {"tools/collect.py": COLL, "app.py": APP}


def main() -> int:
    texts = {n: p.read_text(encoding="utf-8") for n, p in PATHS.items()}
    pending = [(n, l, o, w) for n, l, o, w in REPL if w not in texts[n]]
    if not pending:
        print("[SKIP] Nginx 同步补丁已全部应用")
        return 0
    for p in PATHS.values():
        shutil.copy2(p, p.with_name(p.name + ".bak-ngxsync-%d" % STAMP))
    print("[BAK] app.py / collect.py 已备份 *.bak-ngxsync-%d" % STAMP)
    for name, label, old, new in pending:
        cnt = texts[name].count(old)
        if cnt != 1:
            raise RuntimeError("[ABORT] %s / %s 锚点命中 %d 次" % (name, label, cnt))
        texts[name] = texts[name].replace(old, new, 1)
        print("[OK] %s :: %s" % (name, label))
    for n, s in texts.items():
        ast.parse(s)
        PATHS[n].write_text(s, encoding="utf-8")
    for n, key in (("tools/collect.py", "def collect_nginx()"),
                   ("tools/collect.py", 'run("nginx", collect_nginx, "nginx")'),
                   ("app.py", "_ng_iv = int(conf().get(\"interval_nginx\", 360)"),
                   ("app.py", "每 %s 分钟自动同步")):
        assert key in PATHS[n].read_text(encoding="utf-8"), "落盘校验失败: " + n
    print("[OK] ast + 落盘复读校验通过")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("[FAIL]", exc)
        sys.exit(1)
