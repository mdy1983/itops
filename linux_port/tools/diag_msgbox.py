# -*- coding: utf-8 -*-
"""抓 rs10 的 RealVNC 消息框内容，看具体报什么错。"""
from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import exh_screen as E                                # noqa: E402

OUT = Path("/tmp/msgbox")


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    slug = sys.argv[1] if len(sys.argv) > 1 else "rs10"
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    t = next((x for x in cfg["targets"] if str(x.get("slug")) == slug), None)
    OUT.mkdir(parents=True, exist_ok=True)
    E.purge_viewers()

    conf = E.prepare_conf(t, E.configured_size(t))
    print("使用凭据:", conf)
    for line in conf.read_text(encoding="utf-8").splitlines():
        if not line.lower().startswith(("password=", "identity=")):
            print("   ", line)

    s = E.Session(t)
    s.start_xvfb()
    s.start_viewer()
    env = s._env()

    for i in range(25):
        time.sleep(1.5)
        for w, nm in E.list_windows(s.display):
            if not nm:
                continue
            geo = E.window_geometry(w, s.display)
            print("[%2ds] win=%s geo=%s  %s" % (i, w, geo, nm[:70]))
            if nm.strip() in ("RealVNC Viewer", "Identity Check"):
                f = OUT / ("%s_%d_%s.png" % (slug, i, nm.strip().replace(" ", "_")))
                E._run_env(["import", "-window", w, str(f)], env, timeout=30)
                print("      -> 已抓", f)
        win = s.find_viewer_window()
        title = s.window_title(win) if win else ""
        if title and E._is_connected_title(title):
            print("[%2ds] 已连接：%s" % (i, title[:80]))
            break
    s.close()
    print("截图目录:", OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
