# -*- coding: utf-8 -*-
"""回归：OA 表格多条 MAC 必须全部解析（尤其第2条有线+A区）。"""
import sys, os, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mon_oa as O

PASS = FAIL = 0
def check(name, got, want):
    global PASS, FAIL
    if got == want: PASS += 1; print("  ✅ %s" % name)
    else: FAIL += 1; print("  ❌ %s got=%r want=%r" % (name, got, want))

# 真实审批单的表格结构（唐春成单，2026-12-01）
TABLE_JSON = json.dumps([
    {"rowValue": [
        {"label": "MAC地址", "value": "02-00-00-00-00-01", "key": "TextField_1"},
        {"label": "设备名称", "value": "笔记本", "key": "TextField_2"},
        {"label": "网络类型", "value": "无线网络", "key": "TextField_3"},
    ]},
    {"rowValue": [
        {"label": "MAC地址", "value": "02-00-00-00-00-02", "key": "TextField_1"},
        {"label": "设备名称", "value": "笔记本", "key": "TextField_2"},
        {"label": "网络类型", "value": "有线网络", "key": "TextField_3"},
        {"label": "区域", "value": "A区", "key": "TextField_4"},
    ]},
], ensure_ascii=False)

values = [
    {"name": "申请人", "value": "唐春成"},
    {"name": "新增MAC地址", "value": TABLE_JSON},
    {"name": "申请描述和备注", "value": "使用个人电脑"},
]

print("=== parse_form 单行（旧行为，确认缺陷）===")
f = O.parse_form(values, {})
print("  解析: mac=%s region=%s" % (f.get("mac"), f.get("region")))

print("\n=== parse_form_rows 多行（新修复）===")
rows = O.parse_form_rows(values, {}, f)
check("解析出 2 行", len(rows), 2)
if len(rows) >= 2:
    check("第1条 = 无线MAC", rows[0].get("mac"), "02-00-00-00-00-01")
    check("第1条 无区域（无线不分区）", rows[0].get("region"), "")
    check("第2条 = 有线MAC", rows[1].get("mac"), "02-00-00-00-00-02")
    check("第2条 区域=A区有线", rows[1].get("region"), "A区有线")
    check("第2条 继承申请人", rows[1].get("name"), "唐春成")
    check("第2条 继承备注", rows[1].get("note"), "使用个人电脑")

print("\n=== 无线+有线混合：有线行保留区域 ===")
rows2 = O.parse_form_rows(values, {}, f)
wired = [r for r in rows2 if "02-00-00-00-00-02" in str(r.get("mac"))]
check("有线行 1 条", len(wired), 1)
check("有线行 region=A区有线", wired[0].get("region") if wired else None, "A区有线")

print("\n=== 单行表格不应多算 ===")
single = [{"name": "新增MAC地址", "value": json.dumps([
    {"rowValue": [{"label": "MAC地址", "value": "AA-BB-CC-DD-EE-FF"},
                  {"label": "网络类型", "value": "无线网络"}]}],
    ensure_ascii=False)}]
check("单行表格 → 1 行", len(O.parse_form_rows(single, {})), 1)

print("\n=== 结果: %d PASS, %d FAIL ===" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
