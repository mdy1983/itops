# -*- coding: utf-8 -*-
"""回归：平台 SQL 里不能出现会被 pymysql 误当占位符的裸 %（如 DATE_FORMAT 的 %H/%i）。

用 AST 扫描 app.py 中所有 SQL 字符串字面量，模拟 cur.execute(sql, args or ()) 的
`sql % ()` 行为；若抛异常，说明该 SQL 会在运行时崩并被 except 吞掉。
"""
import ast, os, sys

APP = "app.py"
src = open(APP, encoding="utf-8").read()
tree = ast.parse(src)

problems = []
checked = 0

# 只检查长得像 SQL 的字符串常量
SQL_MARKERS = ("SELECT ", "INSERT ", "UPDATE ", "DELETE ", "SHOW ", "ALTER ", "CREATE ")

for node in ast.walk(tree):
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        continue
    s = node.value
    if not any(m in s.upper() for m in SQL_MARKERS):
        continue
    checked += 1
    # 跳过带 %s 占位符的（那些本来就是参数化 SQL，args 非空）
    if "%s" in s:
        continue
    try:
        _ = s % ()
    except Exception as e:
        problems.append((node.lineno, type(e).__name__, str(e)[:60],
                         s.strip().replace("\n", " ")[:110]))

print("检查 SQL 字面量 %d 条" % checked)
if problems:
    print("❌ 发现 %d 条会在 execute(sql, ()) 时崩溃的 SQL：" % len(problems))
    for ln, typ, msg, snippet in problems:
        print("   L%-6s %-16s %-40s | %s" % (ln, typ, msg, snippet))
else:
    print("✅ 未发现裸 % 被当占位符的 SQL")

# 针对性断言：mac 页今日明细改用 SUBSTRING_INDEX
check_src = src
assert "DATE_FORMAT(created_at, '%H:%i')" not in check_src, "DATE_FORMAT %H:%i 仍在"
assert "SUBSTRING_INDEX(created_at, ' ', 2) AS tm" in check_src, "SUBSTRING_INDEX 未在"
print("✅ 今日操作明细已用 SUBSTRING_INDEX（避开 %H/%i）")
sys.exit(1 if problems else 0)
