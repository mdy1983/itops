# -*- coding: utf-8 -*-
"""用线上真实缓存渲染 arp 页片段，确认新列与提示文案都在 HTML 里。"""
import sys
sys.path.insert(0, "/opt/mon-platform")
import mon_traffic as mt
import app as A

d, age = mt.read_cache()
html = A._arp_inner(d, age or 0)
print("HTML len:", len(html))
for key in ("流量占比", "Mb/s", "会话多≠流量大", "入向+出向字节差值", "colspan=9"):
    print("  %-18s -> %s" % (key, key in html))
# 抽一行占比单元格看结构
i = html.find("流量占比")
print("SAMPLE:", html[i - 120:i + 40].replace("\n", " ")[:160])
