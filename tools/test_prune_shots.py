# -*- coding: utf-8 -*-
"""prune_shots 回归测试：7 天保留策略。

用临时目录模拟 shots/ 结构，monkeypatch vnc_monitor.BASE_DIR，
不触碰真实数据。全部通过输出 PASS，失败输出 FAIL 并退出码 1。
"""
import shutil
import sys
import tempfile
import datetime as dt
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import vnc_monitor  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = ""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name}  {detail}")


def make_tree(root: Path, dirs, files=()):
    for name in dirs:
        (root / name / "some_target").mkdir(parents=True, exist_ok=True)
        (root / name / "some_target" / "screen.png").write_bytes(b"x" * 10)
    for name in files:
        (root / name).write_bytes(b"y" * 10)


def run_case(dirs, files, keep_days):
    """建临时 shots/ 树 -> 执行 prune -> 返回 (removed, root)。"""
    tmp = Path(tempfile.mkdtemp(prefix="prune_test_"))
    old_base = vnc_monitor.BASE_DIR
    vnc_monitor.BASE_DIR = tmp
    try:
        make_tree(tmp / "shots", dirs, files)
        removed = vnc_monitor.prune_shots(keep_days)
        return removed, tmp
    finally:
        vnc_monitor.BASE_DIR = old_base


def cleanup(tmp: Path):
    shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    today = dt.date.today()

    # 1) keep_days=7：保留今天和前 6 天，删 7 天前
    old1 = (today - dt.timedelta(days=7)).strftime("%Y-%m-%d")
    old2 = (today - dt.timedelta(days=30)).strftime("%Y-%m-%d")
    keep6 = (today - dt.timedelta(days=6)).strftime("%Y-%m-%d")
    keep1 = (today - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    removed, tmp = run_case([old1, old2, keep6, keep1, today.strftime("%Y-%m-%d")], [], 7)
    check("7天保留：过期目录数", removed == 2, f"removed={removed}")
    check("7天保留：old1 已删", not (tmp / "shots" / old1).exists())
    check("7天保留：old2 已删", not (tmp / "shots" / old2).exists())
    check("7天保留：前6天保留", (tmp / "shots" / keep6).exists())
    check("7天保留：昨天保留", (tmp / "shots" / keep1).exists())
    check("7天保留：今天保留", (tmp / "shots" / today.strftime("%Y-%m-%d")).exists())
    cleanup(tmp)

    # 2) 非日期目录与文件不动
    old = (today - dt.timedelta(days=10)).strftime("%Y-%m-%d")
    removed, tmp = run_case([old], ["_test_scroll", "index.html"], 7)
    check("非日期项：目录数只算日期目录", removed == 1, f"removed={removed}")
    check("非日期项：_test_scroll 保留", (tmp / "shots" / "_test_scroll").exists())
    check("非日期项：index.html 保留", (tmp / "shots" / "index.html").exists())
    check("非日期项：过期日期目录已删", not (tmp / "shots" / old).exists())
    cleanup(tmp)

    # 3) keep_days=1：只保留今天
    y = (today - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    removed, tmp = run_case([y, today.strftime("%Y-%m-%d")], [], 1)
    check("1天保留：昨天删除", not (tmp / "shots" / y).exists() and removed == 1, f"removed={removed}")
    check("1天保留：今天保留", (tmp / "shots" / today.strftime("%Y-%m-%d")).exists())
    cleanup(tmp)

    # 4) keep_days<=0：不删任何东西
    old = (today - dt.timedelta(days=60)).strftime("%Y-%m-%d")
    removed, tmp = run_case([old], [], 0)
    check("keep_days=0：不删", removed == 0 and (tmp / "shots" / old).exists(), f"removed={removed}")
    cleanup(tmp)

    # 5) 根目录不存在：安全返回 0
    tmp = Path(tempfile.mkdtemp(prefix="prune_test_"))
    old_base = vnc_monitor.BASE_DIR
    vnc_monitor.BASE_DIR = tmp
    try:
        removed = vnc_monitor.prune_shots(7)  # tmp/shots 不存在
        check("根目录缺失：返回0", removed == 0, f"removed={removed}")
    finally:
        vnc_monitor.BASE_DIR = old_base
    cleanup(tmp)

    # 6) 目录残留有只读/深层文件时 ignore_errors 不抛异常
    old = (today - dt.timedelta(days=10)).strftime("%Y-%m-%d")
    removed, tmp = run_case([old], [], 7)
    check("正常深层树：删除成功", removed == 1 and not (tmp / "shots" / old).exists())
    cleanup(tmp)

    print(f"\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
