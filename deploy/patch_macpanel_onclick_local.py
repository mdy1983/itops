# -*- coding: utf-8 -*-
"""把 macPanel onclick 引号修复同步到本地两处 app.py 副本（防回灌覆盖）。"""
import ast, sys

paths = [
    r"C:\ITops\mon-platform\app.py",
    r"C:\Users\YOUR_USER\WorkBuddy\统一监控平台\deploy\mon-platform\app.py",
]

def fix(arg):
    old = "onclick='macPanel(\\'%s\\')'" % arg
    new = "onclick=\\\"macPanel('%s')\\\"" % arg
    return old, new

for p in paths:
    try:
        src = open(p, encoding="utf-8").read()
    except FileNotFoundError:
        print("SKIP(不存在):", p)
        continue
    done = 0
    ok = True
    for arg in ("", "ops", "conf"):
        old, new = fix(arg)
        n = src.count(old)
        if n != 1:
            print("ABORT %s arg=%r 匹配%d" % (p, arg, n)); ok = False; break
        src = src.replace(old, new); done += 1
    if not ok:
        continue
    ast.parse(src)
    open(p, "w", encoding="utf-8").write(src)
    print("OK:", p, "修复", done, "处")
