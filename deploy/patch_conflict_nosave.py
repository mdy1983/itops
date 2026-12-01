# -*- coding: utf-8 -*-
"""修复：编辑保存时若"无字段变化"但该 MAC 仍是转手冲突(conflict=1)，
也执行"归一全部登记人为当前使用人 + 清除冲突"（否则被"没有字段变化"挡下，冲突永远删不掉）。
备份 + 计数校验(=1) + ast.parse。"""
import shutil, time, ast, sys

P = "/opt/mon-platform/app.py"
bak = "%s.bak-confnosave-%d" % (P, int(time.time()))
shutil.copy(P, bak)
src = open(P, encoding="utf-8").read()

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

n = src.count(old)
if n != 1:
    print("ABORT: 匹配 %d 处(期望1)，未写入" % n)
    sys.exit(1)
src = src.replace(old, new)
ast.parse(src)
open(P, "w", encoding="utf-8").write(src)
ast.parse(open(P, encoding="utf-8").read())
chk = open(P, encoding="utf-8").read()
print("无变化也清冲突分支:", "没有字段变化，未做修改" in chk and "归一登记人，清除转手冲突" in chk)
print("先于 没有字段变化 判断:", chk.index("归一登记人，清除转手冲突") < chk.index("flash(\"没有字段变化"))
print("backup:", bak)
print("DONE")
