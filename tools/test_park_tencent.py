# -*- coding: utf-8 -*-
"""巡检收尾「右侧中间点一下」回归测试（2026-09-23）。

背景（用户报障）：右侧6个屏 / 左2上 / 左2中 / 左2下 这 4 个目标跑的是
腾讯云控制台，画面上那个「全部云产品」悬浮菜单悬停即展开（从左侧铺到画面中间），
把右边的监控 dashboard 盖住。原来的收尾动作只是把光标移到画面正中
（50%,50%）—— 这个点**正好落在悬浮菜单面板范围内**，菜单一旦被触发就永远挂着。

需求（用户确认）：收尾时把鼠标移到「画面右边中间」并**单击一次**，
点空白处把悬浮菜单关掉，光标也停在右边不挡 dashboard。

覆盖：
  1. config：4 个目标有 cursor 覆盖，其余目标没有；全局 cursor 不变
  2. 普通目标：收尾只移动、不点击（回归，别把点击扩散到全部屏）
  3. left2a 类单屏：移到 (94%,50%) 并单击一次，落点正确
  4. right6 六联屏：按 (i-0.06)/6 逐屏点右侧中间（屏1/屏5/屏6），最后停在 (99%,50%)
  5. park_after_inspect=false 的关闭开关仍然生效
  6. Windows(screen_recover) 与 Linux(exh_input) 两个实现行为一致

不连 VNC、不动真鼠标（move_pointer / click_at 都被替换成记录器）。
"""
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "linux_port"))

import screen_recover as SR            # noqa: E402  Windows 实现
import exh_input as EI                 # noqa: E402  Linux 实现

PASS, FAIL = 0, 0
CFG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("[PASS] %s" % name)
    else:
        FAIL += 1
        print("[FAIL] %s  %s" % (name, detail))


def target_of(slug):
    for t in CFG.get("targets", []):
        if t.get("slug") == slug:
            return t
    raise KeyError(slug)


class Recorder:
    """替换 move_pointer / click_at，记录调用顺序。"""

    def __init__(self, mod):
        self.mod = mod
        self.calls = []
        self._orig = (mod.move_pointer, mod.click_at)
        mod.move_pointer = self._move
        mod.click_at = self._click

    def _move(self, win, rx, ry, settle=0.1):
        self.calls.append(("move", round(float(rx), 4), round(float(ry), 4)))
        return True

    def _click(self, win, rx=0.5, ry=0.5, settle=0.4):
        self.calls.append(("click", round(float(rx), 4), round(float(ry), 4)))
        return True

    def restore(self):
        self.mod.move_pointer, self.mod.click_at = self._orig

    def clicks(self):
        return [(x, y) for k, x, y in self.calls if k == "click"]

    def moves(self):
        return [(x, y) for k, x, y in self.calls if k == "move"]

    def last(self):
        return self.calls[-1] if self.calls else None


def fake_finder(hits=(12345, 0, "RealVNC Viewer")):
    def _f(target):
        return [hits]
    return _f


def run_for(mod, tag):
    print("--- %s ---" % tag)

    # 1) 普通目标：只移动不点击
    rec = Recorder(mod)
    try:
        ok, how = mod.park_target(target_of("bs3"), CFG, finder=fake_finder())
    finally:
        rec.restore()
    check("%s 普通屏只移动不点击" % tag,
          ok and rec.clicks() == [] and rec.moves() == [(0.5, 0.5)],
          "ok=%s clicks=%s moves=%s" % (ok, rec.clicks(), rec.moves()))
    check("%s 普通屏返回 parked" % tag, how == "parked", "how=%s" % how)

    # 2) 腾讯云单屏：移到右边中间并点一下
    rec = Recorder(mod)
    try:
        ok, how = mod.park_target(target_of("left2a"), CFG, finder=fake_finder())
    finally:
        rec.restore()
    check("%s 腾讯云单屏在 (94%%,50%%) 单击一次" % tag,
          ok and rec.clicks() == [(0.94, 0.5)], "clicks=%s" % rec.clicks())
    check("%s 腾讯云单屏最终停在右边中间" % tag,
          rec.last() == ("move", 0.94, 0.5), "last=%s" % (rec.last(),))
    check("%s 点击后返回 parked+click" % tag, how == "parked+click", "how=%s" % how)

    # 3) 六联屏：逐屏点右侧中间
    rec = Recorder(mod)
    try:
        mod.park_target(target_of("right6"), CFG, finder=fake_finder())
    finally:
        rec.restore()
    expect = [(0.1567, 0.5), (0.8233, 0.5), (0.99, 0.5)]
    check("%s 六联屏按顺序点 3 块腾讯云屏的右侧中间" % tag,
          rec.clicks() == expect, "clicks=%s" % rec.clicks())
    check("%s 六联屏最后停在最右侧屏的右边中间" % tag,
          rec.last() == ("move", 0.99, 0.5), "last=%s" % (rec.last(),))

    # 4) 关闭开关仍然生效
    rec = Recorder(mod)
    t = dict(target_of("left2a"))
    t["cursor"] = dict(t["cursor"], park_after_inspect=False)
    try:
        ok, how = mod.park_target(t, CFG, finder=fake_finder())
    finally:
        rec.restore()
    check("%s park_after_inspect=false 仍然禁用收尾动作" % tag,
          (ok is False) and how == "disabled" and not rec.calls,
          "ok=%s how=%s calls=%s" % (ok, how, rec.calls))

    # 5) 目标级 click_points 可被单独覆盖（不动 config 也生效）
    rec = Recorder(mod)
    t = dict(target_of("bs3"))
    t["cursor"] = {"to_ratio": [0.9, 0.4], "click_points": [[0.9, 0.4]]}
    try:
        ok, _ = mod.park_target(t, CFG, finder=fake_finder())
    finally:
        rec.restore()
    check("%s 任意目标可加 click_points 覆盖" % tag,
          ok and rec.clicks() == [(0.9, 0.4)], "clicks=%s" % rec.clicks())


def main():
    print("=" * 62)
    print("收尾「右侧中间点一下」回归")
    print("=" * 62)

    print("--- 1. 配置检查 ---")
    overrides = {t["slug"]: t["cursor"] for t in CFG["targets"] if t.get("cursor")}
    check("只有 4 个腾讯云目标带 cursor 覆盖",
          set(overrides) == {"right6", "left2a", "left2b", "left2c"},
          "实际 %s" % sorted(overrides))
    check("左2三块屏都是「右边中间 + 单击」",
          all(overrides[s]["to_ratio"] == [0.94, 0.5] and overrides[s]["click_after_park"]
              for s in ("left2a", "left2b", "left2c")),
          json.dumps({s: overrides[s] for s in ("left2a", "left2b", "left2c")},
                     ensure_ascii=False))
    pts = overrides["right6"].get("click_points") or []
    # 换算回「第几块屏的百分之几」：(x*6) 的小数部分 ≈ 0.94，整数部分 = 屏号-1
    scaled = [p[0] * 6 for p in pts]
    check("六联屏 3 个点击点分别落在屏1/屏5/屏6 的右侧中间",
          len(pts) == 3
          and all(abs(p[1] - 0.5) < 1e-9 for p in pts)
          and all(abs(s - int(s) - 0.94) < 0.01 for s in scaled)
          and [int(s) for s in scaled] == [0, 4, 5],
          "points=%s → 屏%s" % (pts, [int(s) + 1 for s in scaled]))
    check("全局 cursor 仍是停画面正中、不点击",
          CFG["cursor"].get("mode") == "center"
          and CFG["cursor"].get("to_ratio") == [0.5, 0.5]
          and not CFG["cursor"].get("click_after_park"),
          json.dumps(CFG["cursor"], ensure_ascii=False))

    run_for(SR, "Windows/screen_recover")
    run_for(EI, "Linux/exh_input")

    print("=" * 62)
    print("结果：%d 通过 / %d 失败" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
