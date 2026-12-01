# -*- coding: utf-8 -*-
"""执行一段 JS（从文件读），结果写 JSON。避免 PowerShell/bash 引号转义地狱。"""
import json
import os
import sys

for _k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY",
           "ALL_PROXY", "no_proxy", "NO_PROXY"):
    os.environ.pop(_k, None)
os.environ["NO_PROXY"] = "*"

js_path, out_path = sys.argv[1], sys.argv[2]
# 可选第三个参数：标签页选择（序号 或 URL 子串）
pick = sys.argv[3] if len(sys.argv) > 3 else ""
with open(js_path, encoding="utf-8") as f:
    js = f.read()

from playwright.sync_api import sync_playwright
import urllib.request

CDP = "http://203.0.113.1:9222"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
for _ in range(30):
    try:
        opener.open(CDP + "/json/version", timeout=3).read()
        break
    except Exception:
        import time
        time.sleep(0.5)

res = {"ok": False, "data": None, "error": ""}
try:
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp(CDP, timeout=30000)
        ctx = b.contexts[0]
        pages = ctx.pages
        page = None
        if pick:
            if pick.isdigit():
                idx = int(pick)
                page = pages[idx] if idx < len(pages) else None
            else:
                for pg in pages:
                    if pick in (pg.url or ""):
                        page = pg
                        break
        if page is None:
            # 默认选第一个 http(s) 页面（跳过 chrome:// 内部页）
            cands = [pg for pg in pages if (pg.url or "").startswith("http")]
            page = cands[0] if cands else pages[-1]
        page.wait_for_timeout(1200)
        res["data"] = page.evaluate(js)
        res["url"] = page.url
        res["ok"] = True
except Exception as e:
    res["error"] = "%s: %s" % (type(e).__name__, str(e)[:400])

with open(out_path, "w", encoding="utf-8") as f:
    json.dump(res, f, ensure_ascii=False, indent=1)
print(json.dumps(res, ensure_ascii=False)[:3000])
