# -*- coding: utf-8 -*-
"""实机验证输入层：哪种方式发 F5/点击/滚轮真的能到远端。

用法: ./venv/bin/python tools/test_input_live.py [slug]
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import numpy as np                                     # noqa: E402
from PIL import Image                                  # noqa: E402

import exh_screen as E                                 # noqa: E402

OUT = BASE / "shots" / "_input_test"


def xdo(args, env, timeout=10):
    p = subprocess.run(["xdotool"] + [str(a) for a in args], capture_output=True,
                       timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    return p.returncode, p.stdout.decode("utf-8", "replace"), \
        p.stderr.decode("utf-8", "replace")


def diff_ratio(a: Image.Image, b: Image.Image) -> float:
    ga = np.asarray(a.convert("L").resize((160, 90)), dtype=np.float32)
    gb = np.asarray(b.convert("L").resize((160, 90)), dtype=np.float32)
    return float(np.mean(np.abs(ga - gb) > 8))


def main() -> int:
    logging.basicConfig(level=logging.WARNING)
    slug = (sys.argv[1] if len(sys.argv) > 1 else "rs11").lower()
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    t = next((x for x in cfg["targets"] if str(x.get("slug")) == slug), None)
    OUT.mkdir(parents=True, exist_ok=True)
    E.purge_viewers()
    s = E.get_session(t)
    if not s.ensure():
        print("连不上", slug)
        return 1
    env = s._env()
    win = s.win
    print("目标 %s win=%s display=%s" % (slug, win, s.display))

    # ---- focus 的各变体 ----
    print("\n[焦点相关]")
    for args in (["windowfocus", win], ["windowfocus", "--sync", win],
                 ["windowraise", win], ["windowactivate", win]):
        rc, out, err = xdo(args, env, timeout=8)
        print("   %-28s rc=%s %s" % (" ".join(str(a) for a in args), rc,
                                     (err or out).strip()[:70]))

    base = s.shot(OUT / ("%s_base.png" % slug))
    print("   基准画面 std=%.1f" % float(np.asarray(base.convert("L")).std()))

    # ---- 发 F5 的两种方式 ----
    print("\n[F5 发送方式]")
    results = []
    for name, caller in (
        ("xdotool key --window <win>", lambda: xdo(["key", "--window", win,
                                                    "--clearmodifiers", "F5"], env)),
        ("windowfocus + key", lambda: (xdo(["windowfocus", win], env),
                                       xdo(["key", "--clearmodifiers", "F5"], env))[-1]),
        ("windowfocus --sync + key", lambda: (xdo(["windowfocus", "--sync", win], env),
                                              xdo(["key", "--clearmodifiers", "F5"], env))[-1]),
    ):
        before = s.shot(OUT / ("%s_b.png" % slug))
        rc, out, err = caller()
        time.sleep(9)
        after = s.shot(OUT / ("%s_a.png" % slug))
        d = diff_ratio(before, after)
        ok = bool(after) and d >= 0.005
        results.append((name, rc, d, ok))
        print("   %-28s rc=%s 画面变化 %5.2f%%  %s" % (name, rc, d * 100,
                                                      "✅ 生效" if ok else "❌ 无效"))

    # ---- 鼠标点击 ----
    print("\n[鼠标点击]")
    b = s.shot(OUT / ("%s_mb.png" % slug))
    geo = E.window_geometry(str(win), s.display)
    cx, cy = geo[0] + geo[2] // 2, geo[1] + geo[3] // 2
    rc1, _, e1 = xdo(["mousemove", str(cx), str(cy)], env)
    time.sleep(0.3)
    rc2, _, e2 = xdo(["click", "1"], env)
    print("   mousemove rc=%s / click rc=%s  %s" % (rc1, rc2, (e1 + e2).strip()[:60]))
    time.sleep(5)
    a = s.shot(OUT / ("%s_ma.png" % slug))
    print("   点击后画面仍正常: %s" % (bool(a) and float(np.asarray(a.convert("L")).std()) >= 6))

    # ---- 滚轮 ----
    print("\n[滚轮]")
    b2 = s.shot(OUT / ("%s_wb.png" % slug))
    xdo(["mousemove", str(cx), str(cy)], env)
    for _ in range(4):
        xdo(["click", "5"], env)
        time.sleep(0.2)
    time.sleep(3)
    a2 = s.shot(OUT / ("%s_wa.png" % slug))
    d2 = diff_ratio(b2, a2)
    print("   下滚 4 格后画面变化 %.2f%%  %s" % (d2 * 100,
                                             "✅ 可交互" if d2 >= 0.001 else "（页面无滚动，正常）"))

    s.close()
    print("\n截图目录:", OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
