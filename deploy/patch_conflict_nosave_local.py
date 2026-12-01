# -*- coding: utf-8 -*-
"""把"无字段变化也清转手冲突"改动同步到本地两处 app.py 副本（防回灌）。"""
import ast, os

paths = [
    r"C:\ITops\mon-platform\app.py",
    r"C:\Users\YOUR_USER\WorkBuddy\统一监控平台\deploy\mon-platform\app.py",
]
old = '''                    if not changed:
                        flash("没有字段变化，未做修改")
                    else:'''
new = '''                    if not changed and row.get("conflict"):
                        ex("UPDATE mac_registry SET names=%s, conflict=0 WHERE mac=%s",
                           (f["name"], orig))
                        _mac_log("edit", key, macf, f["name"],
                                 "归一登记人，清除转手冲突（原：%s）" % (row.get("names") or "-"),
                                 bool(f.get("push")), by)
                        flash("✅ 已归一登记人为「%s」，清除转手冲突" % f["name"])
                        return redirect(url_for("mac_view"))
                    if not changed:
                        flash("没有字段变化，未做修改")
                    else:'''

for p in paths:
    if not os.path.exists(p):
        print("SKIP(不存在):", p); continue
    src = open(p, encoding="utf-8").read()
    n = src.count(old)
    if n != 1:
        print("ABORT %s 匹配%d" % (p, n)); continue
    src = src.replace(old, new)
    ast.parse(src)
    open(p, "w", encoding="utf-8").write(src)
    print("OK:", p)
