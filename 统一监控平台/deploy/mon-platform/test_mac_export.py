# -*- coding: utf-8 -*-
"""MAC 导出回归：验证零依赖 xlsx 生成器合法 + 列定义 + XML 转义。"""
import sys, os, io, json, zipfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 只加载 app 的导出辅助函数（避免 import 整个 Flask app 的 DB 连接）
import ast
SRC = open("app.py", encoding="utf-8").read()
TREE = ast.parse(SRC)
ns = {}
for node in TREE.body:
    if isinstance(node, ast.FunctionDef) and node.name in (
            "_xml_escape", "_xlsx_col_letter", "_build_xlsx"):
        exec(compile(ast.Module(body=[node], type_ignores=[]), "app.py", "exec"), ns)
    if isinstance(node, ast.Assign):
        for tgt in node.targets:
            if isinstance(tgt, ast.Name) and tgt.id == "MAC_EXPORT_COLS":
                exec(compile(ast.Module(body=[node], type_ignores=[]), "app.py", "exec"), ns)

_build_xlsx = ns["_build_xlsx"]
_col = ns["_xlsx_col_letter"]
_esc = ns["_xml_escape"]

PASS = FAIL = 0
def check(name, got, want):
    global PASS, FAIL
    ok = (got == want) if not isinstance(want, (list, tuple)) else (list(got) == list(want))
    if ok:
        PASS += 1; print("  ✅ %s" % name)
    else:
        FAIL += 1; print("  ❌ %s  got=%r want=%r" % (name, got, want))

print("=== 列号转换 ===")
check("1->A", _col(1), "A")
check("26->Z", _col(26), "Z")
check("27->AA", _col(27), "AA")
check("702->ZZ", _col(702), "ZZ")

print("\n=== XML 转义 ===")
check("& 转义", _esc("A&B"), "A&amp;B")
check("< > 转义", _esc("<x>"), "&lt;x&gt;")
check("引号转义", _esc('a"b'), "a&quot;b")
check("None 空", _esc(None), "")

print("\n=== xlsx 生成 + openpyxl 解析 ===")
headers = ["MAC地址", "使用人", "部门", "备注"]
rows = [
    ["B4:96:91:8E:63:B7", "张三", "开发部", "含特殊字符 <>&\"'"],
    ["A4:B1:C1:F0:05:FF", "李四", "市场部", ""],
    ["00:11:22:33:44:55", "王五", "", "空部门"],
]
data = _build_xlsx(headers, rows)
check("返回 bytes", isinstance(data, bytes), True)
check("是合法 zip", zipfile.is_zipfile(io.BytesIO(data)), True)

try:
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data))
    ws = wb.active
    check("sheet 名", ws.title, "MAC登记")
    check("表头", [c.value for c in ws[1]], headers)
    check("第1行数据", [c.value for c in ws[2]], rows[0])
    check("第3行数据", [c.value for c in ws[4]], rows[2])
    check("行数", ws.max_row, 4)
    print("  ℹ openpyxl 成功解析，说明生成的 xlsx 结构合法")
except ImportError:
    print("  ⚠ 本地无 openpyxl，跳过解析验证（zip 结构已验证）")
except Exception as e:
    FAIL += 1
    print("  ❌ openpyxl 解析失败: %s: %s" % (type(e).__name__, e))

print("\n=== 列定义完整性 ===")
COLS = ns["MAC_EXPORT_COLS"]
check("11 列", len(COLS), 11)
keys = [k for k, _ in COLS]
check("含 mac_fmt", "mac_fmt" in keys, True)
check("含 dept", "dept" in keys, True)
check("含 region", "region" in keys, True)
check("含 updated_at", "updated_at" in keys, True)

print("\n=== 结果: %d PASS, %d FAIL ===" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
