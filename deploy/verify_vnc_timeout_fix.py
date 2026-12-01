#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""验证 RealVNC 超时弹窗修复（只读 + 清残留弹窗，不启动/关闭任何正常 Viewer）。"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vnc_monitor as vm  # noqa: E402

cfg = vm.load_config()
targets = [t for t in cfg.get("targets", []) if t.get("enabled", True)]
by_slug = {t.get("slug"): t for t in targets}

print("=== 1. 端口预检（真实网络） ===")
checks = []
for slug in ("ls16", "ls14", "rs11", "right6", "left2a"):
    t = by_slug.get(slug)
    if not t:
        print(f"  {slug}: 配置里没有，跳过")
        continue
    st = time.time()
    ok, detail = vm.vnc_port_reachable(t)
    print(f"  {slug:8s} host={t.get('host'):16s} -> {ok!s:5s} {detail}  ({time.time()-st:.2f}s)")
    checks.append((slug, ok))

ls16 = next((ok for s, ok in checks if s == "ls16"), None)
others = [ok for s, ok in checks if s != "ls16"]
assert ls16 is False, "离线的 ls16 应判不可达"
assert others and all(others), "正常目标不能被误杀"
print("  PASS: 离线目标被拦截，正常目标全部放行")

print("=== 2. 错误弹窗识别（当前桌面 24 个正常 Viewer 窗口） ===")
surface = [h for h, _p, t in vm.find_windows(" - RealVNC Viewer")]
dlgs = vm._find_vnc_error_dialogs()
print(f"  正常会话窗口={len(surface)}  误识别为错误弹窗={len(dlgs)}")
assert len(surface) >= 20, "桌面上应有正常 Viewer 窗口（说明巡检在跑）"
assert dlgs == [], f"错误弹窗识别误伤了正常窗口：{dlgs}"
print("  PASS: 无误伤")

print("=== 3. 清理当前残留错误弹窗 ===")
n = vm.dismiss_vnc_error_dialogs()
print(f"  已关闭残留弹窗 {n} 个")

print("=== 4. 关键逻辑就位 ===")
import inspect  # noqa: E402
for fn in ("ensure_viewer", "capture_once", "close_target_viewers"):
    s = inspect.getsource(getattr(vm, fn))
    print(f"  {fn}: {len(s)} 字符")
s_ensure = inspect.getsource(vm.ensure_viewer)
s_capture = inspect.getsource(vm.capture_once)
s_close = inspect.getsource(vm.close_target_viewers)
assert "vnc_port_reachable(target)" in s_ensure
assert "dismiss_vnc_error_dialogs()" in s_ensure
assert "端口不可达" in s_capture and "RealVNC 连接报错" in s_capture
assert "dismiss_vnc_error_dialogs()" in s_close
print("  PASS: 预检 / 弹窗兜底 / 快速失败 / 清理 全部就位")

print("ALL_ASSERTIONS = True")
