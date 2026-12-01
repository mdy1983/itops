# -*- coding: utf-8 -*-
"""验证：把修复后的 macPanel onclick 行按 Python 字符串字面量渲染，确认输出正确 HTML。"""
import ast, re

src = open("/opt/mon-platform/app.py", encoding="utf-8").read()
for i, ln in enumerate(src.splitlines(), 1):
    if "macPanel(" in ln and "onclick" in ln:
        m = re.search(r'"(?:[^"\\]|\\.)*"', ln)
        if not m:
            print(i, "NO_LITERAL"); continue
        rendered = ast.literal_eval(m.group(0))
        om = re.search(r'onclick="[^"]*"', rendered)
        print("行%d 渲染onclick: %s" % (i, om.group(0) if om else "(未见onclick)"))
print("DONE")
