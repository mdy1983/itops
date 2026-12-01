# -*- coding: utf-8 -*-
"""日报图片 URL 加版本参数 + 注释同步（一行 3 列布局 2026-11-09）。"""
import io, os, time, ast

P = os.environ.get("DAILY_PATH", "/opt/mon-platform/mon_daily.py")
src = io.open(P, encoding="utf-8").read()
bak = P + ".bak-3col-%d" % int(time.time())
io.open(bak, "w", encoding="utf-8").write(src)
print("[BAK]", bak)

old = ('    # 饼图由平台 /img/daily-pie.png 实时渲染（2×2 环形图，与网页总览一致）；\n'
       '    # d=<日期> 让每天的图片 URL 不同，避免钉钉按 URL 缓存旧图\n'
       '    pie_url = (f"{PLATFORM_URL}/img/daily-pie.png"\n'
       '               f"?k={mon_chart.image_token(SECRET_KEY)}&d={today}")\n')
new = ('    # 饼图由平台 /img/daily-pie.png 实时渲染（一行 3 列环形图，与网页总览一致）；\n'
       '    # d=<日期> 让每天的图片 URL 不同，v=3col 让布局改版后旧 URL 缓存失效\n'
       '    pie_url = (f"{PLATFORM_URL}/img/daily-pie.png"\n'
       '               f"?k={mon_chart.image_token(SECRET_KEY)}&d={today}&v=3col")\n')
assert src.count(old) == 1, "锚点命中 %d 处" % src.count(old)
io.open(P, "w", encoding="utf-8").write(src.replace(old, new))
ast.parse(io.open(P, encoding="utf-8").read())
print("[OK] mon_daily.py patched + ast OK")
