# -*- coding: utf-8 -*-
"""逐个连接 VNC 目标，抓一张图并报告分辨率 —— 用于新增监控目标时的摸底。

用法：
    python tools/probe_targets.py [输出目录]
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vnc_monitor as vm  # noqa: E402

VNC_DIR = Path(r"C:\Users\YOUR_USER\Desktop\VNC")

CASES = [
    ("左1上-192.0.2.122.vnc", "左1上", "192.0.2.122"),
    ("左1中-192.0.2.127.vnc", "左1中", "192.0.2.127"),
    ("左1下-192.0.2.235.vnc", "左1下", "192.0.2.235"),
    ("左2上-192.0.2.28.vnc", "左2上", "192.0.2.28"),
    ("左2中-VNC：192.0.2.30.vnc", "左2中", "192.0.2.30"),
    ("左2下-192.0.2.31.vnc", "左2下", "192.0.2.31"),
]


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "logs" / "probe"
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = vm.load_config()
    exe = cfg["viewer_exe"]

    report = []
    for fname, name, host in CASES:
        conf = VNC_DIR / fname
        target = {"name": name, "host": host, "vnc_config": str(conf)}
        entry = {"name": name, "host": host, "config_exists": conf.exists()}
        if not conf.exists():
            entry["error"] = "缺少 .vnc 文件"
            report.append(entry)
            print(f"[{name}] 缺少 .vnc 文件：{conf}")
            continue

        try:
            vm.close_target_viewers(target)
            pid = vm.ensure_viewer(target, cfg, wait_seconds=40)
            entry["pid"] = pid
            entry["title"] = vm.find_target_viewer(target)
            img = vm._legacy_capture_once(target, cfg)
            entry["size"] = img.size
            dest = out_dir / f"{name}.png"
            img.save(dest)
            entry["saved"] = str(dest)
            print(f"[{name}] {host}  ->  {img.size}  已保存 {dest.name}")
        except Exception as exc:
            entry["error"] = str(exc)
            print(f"[{name}] {host}  ->  失败：{exc}")
        finally:
            try:
                vm.close_target_viewers(target)
            except Exception:
                pass
            time.sleep(1)
        report.append(entry)

    (out_dir / "probe_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("\n摸底报告：", out_dir / "probe_report.json")
    del exe
    return 0


if __name__ == "__main__":
    sys.exit(main())
