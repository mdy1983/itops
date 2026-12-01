# -*- coding: utf-8 -*-
"""用线上真实数据渲染日报设备总览图，检查新布局尺寸与组数。"""
import sys
sys.path.insert(0, "/opt/mon-platform")
import mon_chart
import app

groups = app.daily_pie_groups()
footer = "数据时间 2026-11-09 13:45 ｜ IT统一运维平台"
png = mon_chart.daily_pie_png(groups, footer=footer)
io_path = "/tmp/pie3.png"
open(io_path, "wb").write(png)
from PIL import Image
print("groups:", [g["title"] for g in groups])
print("png bytes:", len(png))
print("size:", Image.open(io_path).size)
print("saved:", io_path)
