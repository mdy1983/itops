#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""清理 mon_dns.py 被旧版补丁重复追加的第二份 sync_snapshot 定义。

旧版 /tmp/patch_dnssync.py 重放时把早前版本（默认 tuple cursor + TEXT 建表定义）
又追加到文件末尾，后定义会覆盖已修复的 DictCursor / LONGTEXT 版本，
导致 sync_snapshot() 再次报 tuple indices / Data too long。

本脚本保留第一份（已修复版），删除从第二份标记到文件末尾的内容。
幂等：若只有一份则跳过；ast 校验 + 备份。
"""
import ast
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("DNSPATCH_ROOT") or "/opt/mon-platform")
SRC = ROOT / "mon_dns.py"
STAMP = int(time.time())
MARK = ("\n# --------------------------------------------------------------------------\n"
        "# 服务器内容定时快照（每 6 小时；网页「立即同步」也走这里）\n"
        "# --------------------------------------------------------------------------\n")


def main() -> int:
    text = SRC.read_text(encoding="utf-8")
    n = text.count(MARK)
    print("快照代码块出现次数 =", n)
    if n == 1:
        print("[SKIP] 只有一份，无需清理")
        return 0
    if n != 2:
        raise RuntimeError("[ABORT] 预期 1 或 2 份，实际 %d 份" % n)
    parts = text.split(MARK)
    # 线上顺序：第 1 份旧版（TEXT/默认游标）、第 2 份修复版（LONGTEXT/DictCursor）。
    # Python 后定义覆盖先定义，实际生效的是最后一份 → 保留最后一份，删掉前面的旧版。
    kept = parts[0] + MARK + parts[-1]
    assert "def sync_snapshot()" in kept and "def last_sync()" in kept
    assert "cursorclass=_pymysql.cursors.DictCursor" in kept, "保留部分必须是已修复 DictCursor 版"
    assert "records_json LONGTEXT NOT NULL" in kept, "保留部分必须是 LONGTEXT 建表版"
    ast.parse(kept)
    shutil.copy2(SRC, SRC.with_name(SRC.name + ".bak-dnsdup-%d" % STAMP))
    SRC.write_text(kept, encoding="utf-8")
    chk = SRC.read_text(encoding="utf-8")
    assert chk.count(MARK) == 1
    assert chk.count("def sync_snapshot()") == 1
    assert "cursorclass=_pymysql.cursors.DictCursor" in chk
    assert "records_json LONGTEXT NOT NULL" in chk
    print("[OK] 已删除重复定义，保留修复版（已备份）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("[FAIL]", exc)
        sys.exit(1)
