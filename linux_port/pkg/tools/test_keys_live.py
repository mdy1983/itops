# -*- coding: utf-8 -*-
"""验证键盘事件是否真的送达远端：用 F11（浏览器全屏切换）做判定。

F5 不可靠 —— 页面重载后画面可能和之前一模一样；F11 会全屏/还原，画面必然大变。
用法: ./venv/bin/python tools/test_keys_live.py [slug]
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

import exh_screen as E                                 # noqa: E402

OUT = Path("/tmp/keytest")


def xdo(args, env, timeout=10):
    p = subprocess.run(["xdotool"] + [str(a) for a in args], capture_output=True,
                       timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    return p.returncode, p.stdout.decode("utf-8", "replace").strip(), \
        p.stderr.decode("utf-8", "replace").strip()


def diff(a, b) -> float:
    ga = np.asarray(a.convert("L").resize((160, 90)), dtype=np.float32)
    gb = np.asarray(b.convert("L").resize((160, 90)), dtype=np.float32)
    return float(np.mean(np.abs(ga - gb) > 8))


def main() -> int:
    logging.basicConfig(level=logging.WARNING)
    slug = (sys.argv[1] if len(sys.argv) > 1 else "rs11").lower()
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    t = next((x for x in cfg["targets"] if str(x.get("slug")) == slug), None)
    OUT.mkdir(parents=True, exist_ok=True)

    s = E.get_session(t)
    print("ensure:", s.ensure())
    env, win = s._env(), s.win
    print("win=%s display=%s title=%s" % (win, s.display, s.window_title(win)[:60]))

    base = s.shot(OUT / "base.png")
    print("基准 std=%.1f" % float(np.asarray(base.convert("L")).std()))

    print("\n--- getwindowfocus ---")
    print("  focus 前 ->", repr(xdo(["getwindowfocus"], env)[1]), "(win=%s)" % win)
    rc, out, err = xdo(["windowfocus", win], env)
    print("  windowfocus rc=%s %s" % (rc, err[:60]))
    time.sleep(0.5)
    print("  focus 后 ->", repr(xdo(["getwindowfocus"], env)[1]))

    print("\n--- 方式1：windowfocus + xdotool key（XTEST，走焦点）---")
    rc, _, err = xdo(["key", "--clearmodifiers", "F11"], env)
    time.sleep(5)
    a = s.shot(OUT / "m1.png")
    print("  rc=%s 画面变化 %.2f%%" % (rc, diff(base, a) * 100))

    print("\n--- 方式2：key --window（XSendEvent，直接发给窗口）---")
    rc, _, err = xdo(["key", "--window", win, "--clearmodifiers", "F11"], env)
    time.sleep(5)
    b = s.shot(OUT / "m2.png")
    print("  rc=%s 与基准变化 %.2f%%" % (rc, diff(base, b) * 100))

    print("\n--- 方式3：xdotool keydown/keyup 分开发 ---")
    xdo(["windowfocus", win], env)
    time.sleep(0.3)
    xdo(["keydown", "F11"], env)
    time.sleep(0.2)
    xdo(["keyup", "F11"], env)
    time.sleep(5)
    c = s.shot(OUT / "m3.png")
    print("  与基准变化 %.2f%%" % (diff(base, c) * 100))

    print("\n结果：变化 >5% 视为按键真的到远端了")
    s.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
