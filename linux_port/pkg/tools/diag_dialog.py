# -*- coding: utf-8 -*-
"""诊断「设备身份校验」对话框：几何、按钮位置、点击后是否消失。

用法: ./venv/bin/python tools/diag_dialog.py <slug>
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

import exh_screen as E                                # noqa: E402

OUT = Path("/tmp/dlg")


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    slug = sys.argv[1] if len(sys.argv) > 1 else "rs10"
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    t = next((x for x in cfg["targets"] if str(x.get("slug")) == slug), None)
    if t is None:
        print("找不到目标", slug)
        return 2
    OUT.mkdir(parents=True, exist_ok=True)

    # 只留一个 viewer，环境干净
    E.purge_viewers()
    s = E.Session(t)
    s.start_xvfb()
    s.start_viewer()
    env = s._env()

    seen = 0
    for i in range(40):
        time.sleep(1)
        rc, out, _ = E._run_env(["xdotool", "search", "--onlyvisible",
                                 "--name", "Identity Check"], env, timeout=6)
        if rc == 0 and out.strip():
            dlg = out.split()[0]
            geo = E.window_geometry(dlg, s.display)
            seen += 1
            print("[%2ds] 第 %d 次看到对话框 %s 几何=%s" % (i, seen, dlg, geo))
            if seen <= 2 and geo:
                E._run_env(["import", "-window", dlg, str(OUT / ("dlg_%d.png" % seen))],
                           env, timeout=30)
                E._run_env(["import", "-window", "root", str(OUT / ("root_%d.png" % seen))],
                           env, timeout=60)
                # 记录点击目标点（不再依赖 xwininfo）
                w, h = geo[2], geo[3]
                print("   69%/92% ->", geo[0] + int(w * 0.69), geo[1] + int(h * 0.92))
                print("   50%/50% ->", geo[0] + w // 2, geo[1] + h // 2)
                print("   ~50%/88% ->", geo[0] + w // 2, geo[1] + int(h * 0.88))
                # 实际点一次 69%/92%，看看下次轮询还在不在
                cx, cy = geo[0] + int(w * 0.69), geo[1] + int(h * 0.92)
                E._run_env(["xdotool", "mousemove", str(cx), str(cy)], env, timeout=6)
                time.sleep(0.3)
                E._run_env(["xdotool", "click", "1"], env, timeout=6)
                time.sleep(1.2)
                rc2, out2, _ = E._run_env(["xdotool", "search", "--onlyvisible",
                                           "--name", "Identity Check"], env, timeout=6)
                print("   点击(%d,%d)后对话框还在？%s" % (
                    cx, cy, "是" if (rc2 == 0 and out2.strip()) else "否"))
        else:
            # 没有对话框：看看是不是已经连上
            win = s.find_viewer_window()
            title = s.window_title(win) if win else ""
            if title and E._is_connected_title(title):
                print("[%2ds] 已连接：%s" % (i, title[:80]))
                break
        if i % 5 == 0:
            for w, nm in E.list_windows(s.display):
                if nm:
                    print("      win=%s %s" % (w, nm[:70]))
    print("共看到对话框 %d 次" % seen)
    for w, nm in E.list_windows(s.display):
        print("  最终窗口: %s %s" % (w, nm[:80]))
    s.close()
    print("截图目录:", OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
