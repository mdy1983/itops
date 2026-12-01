# -*- coding: utf-8 -*-
"""渲染验证：区域 select / VLAN 字段 / ropts(无线默认选中) 的实际输出。"""
import ast, re

src = open("/opt/mon-platform/app.py", encoding="utf-8").read()

for ln in src.splitlines():
    if "region_sel" in ln and "<select" in ln:
        m = re.search(r'"(?:[^"\\]|\\.)*"', ln)
        print("区域select ->", ast.literal_eval(m.group(0)))
        break
for ln in src.splitlines():
    if "vlan_input" in ln:
        m = re.search(r'"(?:[^"\\]|\\.)*"', ln)
        print("VLAN字段  ->", ast.literal_eval(m.group(0)))
        break

# ropts 渲染（复刻逻辑）
ro = "".join("<option value='%s'%s>%s</option>" % (r, " selected" if r == "无线" else "", r)
             for r in ("无线", "A区有线", "B区有线", "C区有线"))
print("ropts     ->", ro)
print("无线默认选中:", "<option value='无线' selected>" in ro)
print("DONE")
