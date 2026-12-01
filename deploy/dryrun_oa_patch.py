"""本地演练：套用 OA 补丁到 app.py 副本并做语法/结构校验（不碰线上文件）。"""
import ast
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_APP = os.environ.get("OA_SRC_APP",
                          r"C:\ITops\mon-platform\app.py")
OUT = os.path.join(HERE, "_oatest", "app.py")

sys.path.insert(0, HERE)
import importlib.util
spec = importlib.util.spec_from_file_location("pop", os.path.join(HERE, "patch_oa_platform.py"))
pop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pop)

src = open(SRC_APP, encoding="utf-8").read()
if "/oa/dingtalk/callback" in src:
    print("[SKIP] 已含 OA 路由")
    sys.exit(0)

for label, old, new in (("导航入口", pop.NAV_OLD, pop.NAV_NEW),
                        ("导航高亮", pop.SUM_OLD, pop.SUM_NEW),
                        ("路由块", pop.TAIL_OLD, pop.BLOCK + pop.TAIL_OLD)):
    cnt = src.count(old)
    if cnt != 1:
        print("[ABORT] %s 锚点命中 %d 次" % (label, cnt))
        sys.exit(1)
    src = src.replace(old, new, 1)
    print("[OK] %s" % label)

try:
    ast.parse(src)
    print("[AST] 通过")
except SyntaxError as e:
    print("[AST] 失败 line %s: %s" % (e.lineno, e.msg))
    lines = src.split("\n")
    for n in range(max(0, e.lineno - 4), min(len(lines), e.lineno + 3)):
        print("   %5d| %s" % (n + 1, lines[n][:150]))
    sys.exit(1)

os.makedirs(os.path.dirname(OUT), exist_ok=True)
with open(OUT, "w", encoding="utf-8") as f:
    f.write(src)

# 结构校验：路由是否齐全
need = ("/oa/dingtalk/callback", "@app.route(\"/oa\")", "/oa/templates",
        "/oa/retry/", "/oa/setup", "/oa/task/")
for n in need:
    print(("  [HIT] " if n in src else "  [MISS] ") + n)
print("lines:", len(src.split("\n")))
print("LOCAL_PATCH_OK")
