# -*- coding: utf-8 -*-
"""日报「设备总览」图：3 张卡片改成一排（用户口径 2026-11-09）。

原来 cols,rows=2,2 → 3 张卡片排成上 2 下 1。改为 cols=3、rows 按组数动态计算，
同时把默认 width 900→1350，保证每张卡片宽度仍约 428px（原 2 列时约 426px），
卡片内部坐标不用改。
"""
import io, os, time, ast

P = os.environ.get("CHART_PATH", "/opt/mon-platform/mon_chart.py")
src = io.open(P, encoding="utf-8").read()


def sub1(s, old, new, tag):
    n = s.count(old)
    assert n == 1, "%s: 期望 1 处，实际 %d" % (tag, n)
    return s.replace(old, new)


bak = P + ".bak-3col-%d" % int(time.time())
io.open(bak, "w", encoding="utf-8").write(src)
print("[BAK]", bak)

src = sub1(src,
    '  * daily_pie_png(groups)      四类设备状态环形饼图（2×2，配色与网页总览一致）\n',
    '  * daily_pie_png(groups)      设备状态环形饼图（一行 3 列，配色与网页总览一致）\n',
    "header")

src = sub1(src,
    '# 日报：四类设备状态饼图（2×2）\n',
    '# 日报：设备状态饼图（一行 3 列）\n',
    "comment")

src = sub1(src,
    'def daily_pie_png(groups, width: int = 900, footer: str = "",\n'
    '                  unit: str = "台设备") -> bytes:\n',
    'def daily_pie_png(groups, width: int = 1350, footer: str = "",\n'
    '                  unit: str = "台设备") -> bytes:\n',
    "signature")

src = sub1(src,
    '    返回 PNG bytes：2×2 发光圆环卡片（深色科技风），配色/状态顺序与网页总览一致。\n',
    '    返回 PNG bytes：一行 3 列发光圆环卡片（深色科技风），\n'
    '    配色/状态顺序与网页总览一致；组数超过 3 时自动换行。\n',
    "docstring")

src = sub1(src,
    '    cols, rows = 2, 2\n',
    '    cols = 3                       # 三张卡片一排（用户口径 2026-11-09）\n'
    '    rows = max(1, (len(groups) + cols - 1) // cols)   # 组数超过 3 自动换行\n',
    "layout")

io.open(P, "w", encoding="utf-8").write(src)
ast.parse(io.open(P, encoding="utf-8").read())
print("[OK] mon_chart.py patched + ast OK")
