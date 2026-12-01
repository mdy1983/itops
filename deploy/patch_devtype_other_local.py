# -*- coding: utf-8 -*-
"""把"设备类型加其他(datalist)"同步到本地两处 app.py 副本（防回灌覆盖）。"""
import re, ast

paths = [
    r"C:\ITops\mon-platform\app.py",
    r"C:\Users\YOUR_USER\WorkBuddy\统一监控平台\deploy\mon-platform\app.py",
]
pat = re.compile(r"<input name='dev_type'[^>]*></div>")
new = ("<input name='dev_type' list='dev_type_opts' placeholder='笔记本 / 手机…'>"
       "<datalist id='dev_type_opts'>"
       "<option value='笔记本'></option><option value='手机'></option>"
       "<option value='台式机'></option><option value='其他'></option>"
       "</datalist></div>")

for p in paths:
    try:
        src = open(p, encoding="utf-8").read()
    except FileNotFoundError:
        print("SKIP(不存在):", p)
        continue
    src2, cnt = pat.subn(new, src)
    if cnt != 1:
        print("ABORT(匹配%d):" % cnt, p)
        continue
    ast.parse(src2)
    open(p, "w", encoding="utf-8").write(src2)
    ok = all("value='%s'" % x in src2 for x in ("笔记本", "手机", "台式机", "其他"))
    print("OK:", p, "四选项齐全=", ok)
