# -*- coding: utf-8 -*-
"""修复 MAC 登记页三张统计卡片 onclick 的引号冲突：
onclick='macPanel(\'ops\')' → onclick=\"macPanel('ops')\"
（属性改双引号、参数保留单引号，避免单引号冲突把属性截断成 macPanel( ）
备份 + 逐条计数校验(=1) + ast.parse + 读回校验。"""
import shutil, time, ast, sys

P = "/opt/mon-platform/app.py"
bak = "%s.bak-macpanel-%d" % (P, int(time.time()))
shutil.copy(P, bak)
src = open(P, encoding="utf-8").read()

def fix(arg):
    old = "onclick='macPanel(\\'%s\\')'" % arg          # 文件里的错误写法
    new = "onclick=\\\"macPanel('%s')\\\"" % arg         # 双引号属性(Python转义) + 单引号参数
    return old, new

for arg in ("", "ops", "conf"):
    old, new = fix(arg)
    n = src.count(old)
    if n != 1:
        print("ABORT arg=%r 匹配 %d 处(期望1)，未写入" % (arg, n))
        sys.exit(1)
    src = src.replace(old, new)

ast.parse(src)
open(P, "w", encoding="utf-8").write(src)
ast.parse(open(P, encoding="utf-8").read())
chk = open(P, encoding="utf-8").read()
print("修复后 onclick=\\\"macPanel( 数量:", chk.count('onclick=\\"macPanel('), "(期望3)")
print("残留错误写法 onclick='macPanel( 数量:", chk.count("onclick='macPanel("), "(期望0)")
print("backup:", bak)
print("DONE")
