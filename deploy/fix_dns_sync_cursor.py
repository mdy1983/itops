#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""修复 mon_dns._db() 游标类型：默认 tuple 与 r["zone"] 字典取值冲突。

补丁 patch_dns_sync.py 首次部署的版本用了默认游标，sync_snapshot() 读快照时
报 TypeError: tuple indices must be integers or slices, not str。
本脚本把连接改成 DictCursor，与平台其它 DB 访问保持一致。

幂等：若已含 DictCursor 则跳过；ast 校验 + 落盘复读；先备份。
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

OLD = '''                            database=_DB.get("database", ""), charset="utf8mb4",
                            autocommit=True)'''
NEW = '''                            database=_DB.get("database", ""), charset="utf8mb4",
                            autocommit=True,
                            cursorclass=_pymysql.cursors.DictCursor)'''


def main() -> int:
    text = SRC.read_text(encoding="utf-8")
    if "cursorclass=_pymysql.cursors.DictCursor" in text:
        print("[SKIP] 已是 DictCursor")
        return 0
    cnt = text.count(OLD)
    if cnt != 1:
        raise RuntimeError("[ABORT] _db() 锚点命中 %d 次（应为 1）" % cnt)
    shutil.copy2(SRC, SRC.with_name(SRC.name + ".bak-dnscursor-%d" % STAMP))
    text = text.replace(OLD, NEW, 1)
    ast.parse(text)
    SRC.write_text(text, encoding="utf-8")
    assert "cursorclass=_pymysql.cursors.DictCursor" in SRC.read_text(encoding="utf-8")
    print("[OK] _db() 改为 DictCursor（已备份）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("[FAIL]", exc)
        sys.exit(1)
