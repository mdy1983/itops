# -*- coding: utf-8 -*-
"""全目标实拍校验：逐台连上去抓一张图，报告分辨率/画面统计/进程内存。

用法（在 /opt/exh-monitor 下）:
    ./venv/bin/python tools/check_capture.py            # 全部目标
    ./venv/bin/python tools/check_capture.py bs1 rs10   # 指定目标
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import numpy as np                                    # noqa: E402
from PIL import Image                                 # noqa: E402

import exh_screen                                     # noqa: E402

OUT = BASE / "shots" / "_check"
LOG = BASE / "logs" / "check_capture.log"


def rss_snapshot() -> dict:
    """统计 wine / Xvfb 相关进程的内存占用（MB）。"""
    info = {"wine": 0.0, "xvfb": 0.0, "count_wine": 0, "count_xvfb": 0}
    for pid_dir in Path("/proc").iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            cmd = (pid_dir / "cmdline").read_bytes().decode("utf-8", "replace")
        except Exception:
            continue
        if "vncviewer.exe" in cmd:
            key = "wine"
        elif "Xvfb" in cmd:
            key = "xvfb"
        else:
            continue
        try:
            for line in (pid_dir / "status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    info[key] += int(line.split()[1]) / 1024.0
                    info["count_" + key] += 1
                    break
        except Exception:
            pass
    return info


def stats(img: Image.Image) -> dict:
    a = np.asarray(img.convert("L"), dtype=np.float32)
    gy, gx = np.gradient(a)
    mag = np.abs(gx) + np.abs(gy)
    return {"mean": round(float(a.mean()), 2), "std": round(float(a.std()), 2),
            "edge": round(float(np.mean(mag > 40)), 4)}


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(LOG, encoding="utf-8")])
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    targets = [t for t in cfg.get("targets", []) if t.get("enabled", True)]
    want = [a.lower() for a in sys.argv[1:]]
    if want:
        targets = [t for t in targets
                   if exh_screen._slug_of(t) in want or t.get("host") in sys.argv[1:]]

    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    t0 = time.time()
    # 开跑前先清场：残留会话 + 陈旧 X 文件（否则会误判「显示号全占用」）
    exh_screen.purge_viewers()
    exh_screen.clean_stale_display_files()
    try:
        for t in targets:
            slug = exh_screen._slug_of(t)
            exp = exh_screen.configured_size(t)
            st = time.time()
            rec = {"slug": slug, "host": t.get("host"), "expect": "%dx%d" % exp}
            try:
                img = exh_screen.capture_once(t, cfg, attempts=2)
                p = OUT / ("%s.png" % slug)
                img.save(p)
                rec.update(size="%dx%d" % img.size, ms=int((time.time() - st) * 1000),
                           **stats(img))
                rec["ok"] = (img.width == exp[0] and img.height == exp[1])
                rec["file"] = str(p)
            except Exception as exc:
                rec.update(size="-", ok=False, err=str(exc)[:120],
                           ms=int((time.time() - st) * 1000))
            rows.append(rec)
            print("%-8s %-16s 期望 %-11s 实拍 %-11s %s  %s" % (
                rec["slug"], rec.get("host"), rec["expect"], rec.get("size", "-"),
                ("耗时 %4dms" % rec["ms"]),
                "✅" if rec.get("ok") else "❌ " + str(rec.get("err", "尺寸不符"))))
    finally:
        # 无论中途查询/异常，都必须把会话收干净（否则会留一堆孤儿 Xvfb/Wine）
        mem = rss_snapshot()
        print("\n===== 汇总 =====")
        okc = sum(1 for r in rows if r.get("ok"))
        print("成功 %d / %d，总耗时 %.0fs" % (okc, len(rows), time.time() - t0))
        print("常驻会话：wine %.0f MB(%d 个)，Xvfb %.0f MB(%d 个)，合计 %.0f MB" % (
            mem["wine"], mem["count_wine"], mem["xvfb"], mem["count_xvfb"],
            mem["wine"] + mem["xvfb"]))
        if rows:
            print("平均单目标耗时 %.1fs" % (sum(r["ms"] for r in rows) / 1000.0 / len(rows)))
        (OUT / "report.json").write_text(
            json.dumps({"rows": rows, "mem": mem}, ensure_ascii=False, indent=1),
            encoding="utf-8")
        exh_screen.shutdown_all()
    return 0 if okc == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
