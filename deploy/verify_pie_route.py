# -*- coding: utf-8 -*-
"""验证钉钉日报里引用的 /img/daily-pie.png 接口返回的也是一行 3 列新图。"""
import io, sys, urllib.request
sys.path.insert(0, "/opt/mon-platform")
import mon_chart
import app
from PIL import Image

k = mon_chart.image_token(app.SECRET_KEY)
url = "http://localhost:8080/img/daily-pie.png?k=%s&d=2026-11-09" % k
try:
    data = urllib.request.urlopen(url, timeout=20).read()
    print("HTTP bytes:", len(data), "size:", Image.open(io.BytesIO(data)).size)
except Exception as e:
    print("HTTP FAIL:", repr(e))
