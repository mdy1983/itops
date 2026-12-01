#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""实机验证：腾讯云屏收尾「移到画面右边中间 + 单击」能不能把悬浮菜单关掉。

在服务器上跑（需要 Xvfb + Wine Viewer + rapidocr）：
    cd /opt/exh-monitor && ./venv/bin/python tools/test_park_tencent_live.py [slug]

流程：干净起会话 -> 截图「点之前」-> 调真实收尾函数 park_target（会点一下）
      -> 等 2.5s -> 截图「点之后」-> 用 OCR 判断悬浮菜单是否消失。

判定依据：腾讯云控制台「全部云产品」菜单展开时 OCR 里会出现
「云服务器 / 对象存储 / 负载均衡 / 轻量应用服务器 / 归档存储」这类产品名。
"""
import datetime
import json
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import numpy as np                       # noqa: E402
from PIL import Image                    # noqa: E402

import exh_screen as E                   # noqa: E402
import exh_input as I                    # noqa: E402
import monitor_detect as D               # noqa: E402

FLYOUT = ("云服务器", "对象存储", "负载均衡", "轻量应用服务器", "归档存储", "弹性网卡")
DASH = ("监控概览", "COS实例", "仪表盘", "主机名称", "分区利用率", "节点")


def load(slug):
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    for t in cfg["targets"]:
        if t["slug"] == slug:
            return cfg, t
    raise KeyError(slug)


def shot(target, cfg, tag):
    img = E.capture_once(target, cfg, attempts=2)
    p = Path("/tmp") / ("park_%s_%s.png" % (target["slug"], tag))
    img.save(p)
    txt = D.ocr_text(img, 80) or ""
    m = D.image_metrics(img)
    fo = [k for k in FLYOUT if k in txt]
    da = [k for k in DASH if k in txt]
    print("  [%s] %s  mean=%.1f std=%.1f edge=%.5f" % (
        tag, p, m["mean"], m["std"], m["edge_density"]))
    print("        悬浮菜单词=%s  dashboard词=%s" % (fo or "无", da or "无"))
    return img, txt, fo, da


def main():
    slug = sys.argv[1] if len(sys.argv) > 1 else "left2a"
    cfg, target = load(slug)
    cursor = dict(cfg.get("cursor") or {})
    cursor.update(target.get("cursor") or {})
    print("目标 %s（%s）cursor 覆盖 = %s" % (slug, target.get("host"),
                                            json.dumps(target.get("cursor"), ensure_ascii=False)))
    print("生效参数：to_ratio=%s click_after_park=%s click_points=%s" % (
        cursor.get("to_ratio"), cursor.get("click_after_park"), cursor.get("click_points")))
    print()
    n = E.purge_viewers()
    print("清场：回收 %d 个残留会话" % n)

    print()
    print("=== 1. 点之前 ===")
    img0, txt0, fo0, da0 = shot(target, cfg, "before")

    print()
    print("=== 2. 执行收尾动作（真实 park_target）===")
    ok, how = I.park_target(target, cfg)
    print("  park_target -> ok=%s method=%s" % (ok, how))
    time.sleep(2.5)

    print()
    print("=== 3. 点之后 ===")
    img1, txt1, fo1, da1 = shot(target, cfg, "after")

    print()
    print("=== 结论 ===")
    print("  点击前菜单词 %d 个 / dashboard词 %d 个" % (len(fo0), len(da0)))
    print("  点击后菜单词 %d 个 / dashboard词 %d 个" % (len(fo1), len(da1)))
    if len(fo0) and not len(fo1):
        print("  ✅ 悬浮菜单已关闭（菜单词全部消失）")
    elif len(fo1) < len(fo0):
        print("  ⚠️ 菜单词减少（%d → %d），可能只是部分收起，需要人工看图" % (len(fo0), len(fo1)))
    elif not len(fo0):
        print("  ℹ️ 点之前菜单就没展开（这一轮本身是干净状态），得换一轮或人工看看")
    else:
        print("  ❌ 菜单仍在，需要调整落点/方式")

    E.shutdown_all()
    print()
    print("截图：/tmp/park_%s_before.png , /tmp/park_%s_after.png" % (slug, slug))
    return 0


if __name__ == "__main__":
    sys.exit(main())
