#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""修复 dns_snapshot.records_json 容量：TEXT(64KB) 不够 → LONGTEXT(4GB)。

首次同步报 pymysql.err.DataError (1406) Data too long for column 'records_json'。
本脚本只改 mon_dns.py 里的建表定义（让以后重建表也是 LONGTEXT）；
已存在表的列类型用部署命令里的 ALTER TABLE 单独改。

幂等：已是 LONGTEXT 则跳过；ast 校验 + 落盘复读；先备份。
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

OLD = "            records_json TEXT NOT NULL,"
NEW = "            records_json LONGTEXT NOT NULL,"


def main() -> int:
    text = SRC.read_text(encoding="utf-8")
    if NEW in text:
        print("[SKIP] 建表定义已是 LONGTEXT")
        return 0
    cnt = text.count(OLD)
    if cnt != 1:
        raise RuntimeError("[ABORT] records_json 锚点命中 %d 次" % cnt)
    shutil.copy2(SRC, SRC.with_name(SRC.name + ".bak-dnslongtext-%d" % STAMP))
    text = text.replace(OLD, NEW, 1)
    ast.parse(text)
    SRC.write_text(text, encoding="utf-8")
    assert NEW in SRC.read_text(encoding="utf-8")
    print("[OK] 建表定义改为 LONGTEXT（已备份）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("[FAIL]", exc)
        sys.exit(1)
