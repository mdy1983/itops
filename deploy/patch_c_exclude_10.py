# -*- coding: utf-8 -*-
"""C 区有线注入目标里排除 198.51.100.10（保留 198.51.100.22/198.51.100.23）。
备份 + 计数校验(=1) + ast.parse + 读回校验。"""
import shutil, time, ast, sys

P = "/opt/mon-platform/mac_sync.py"
bak = "%s.bak-cexcl-%d" % (P, int(time.time()))
shutil.copy(P, bak)
src = open(P, encoding="utf-8").read()

old = '    "C区有线": ["198.51.100.10", "198.51.100.22", "198.51.100.23"],'
new = '    "C区有线": ["198.51.100.22", "198.51.100.23"],'
n = src.count(old)
if n != 1:
    print("ABORT: 匹配 %d 次(期望1)，未写入" % n)
    sys.exit(1)
src = src.replace(old, new)

ast.parse(src)
open(P, "w", encoding="utf-8").write(src)
chk = open(P, encoding="utf-8").read()
ast.parse(chk)

cline = next(l for l in chk.splitlines() if '"C区有线"' in l)
print("新 C区有线:", cline.strip())
print("198.51.100.10 是否仍在文件:", "198.51.100.10" in chk, "(应为 False)")
print("backup:", bak)
print("DONE")
