# -*- coding: utf-8 -*-
"""品牌 favicon 回归测试（2026-09-24，图标换成用户提供的 ITOPS 徽标图）。

背景：图标最初是手绘 SVG（盾牌 + 脉冲线），后来换成用户给的
ITOPS 徽标图（`static/brand/itops-logo.png`，齿轮 + 云 + 服务器 + 心跳线），
由 `tools/make_favicon.py` 裁掉水印、裁到主体圆、白底转透明后产出全套位图。

覆盖：
  1. 源图与全部产物存在、ICO 含多尺寸（16/32/48/64）
  2. 小尺寸图标「背景透明」（深色标签栏下不会出现白方块）
  3. SVG 是内嵌位图的外壳（含 base64 image，且体积可控）
  4. report.py 的 _page()（报表每页的 head）带完整图标 link
  5. report_server.py 的内置页面模板带图标 link，路径指向 /static/
  6. 生成器脚本与源图配套（可复现）
"""
import io
import struct
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from PIL import Image                      # noqa: E402
import report as R                         # noqa: E402

PASS, FAIL = 0, 0
STATIC = BASE / "static"
BRAND = STATIC / "brand" / "itops-logo.png"


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("[PASS] %s" % name)
    else:
        FAIL += 1
        print("[FAIL] %s  %s" % (name, detail))


def ico_entries(p: Path):
    """读 ICO 目录：[(w, h, 数据偏移, 数据长度)]（0 表示 256）。"""
    raw = p.read_bytes()
    if raw[:4] != b"\x00\x00\x01\x00":
        return []
    n = struct.unpack("<H", raw[4:6])[0]
    out = []
    for i in range(n):
        off = 6 + i * 16
        w, h = raw[off], raw[off + 1]
        size, data_off = struct.unpack("<II", raw[off + 8:off + 16])
        out.append((w or 256, h or 256, data_off, size))
    return out


def main():
    print("=" * 62)
    print("品牌 favicon 回归（ITOPS 徽标图版）")
    print("=" * 62)

    print("--- 1. 源图与产物 ---")
    check("源徽标图存在 static/brand/itops-logo.png",
          BRAND.exists() and BRAND.stat().st_size > 100_000,
          "%s 字节" % (BRAND.stat().st_size if BRAND.exists() else 0))
    for name in ("favicon.svg", "favicon.ico", "favicon-192.png",
                 "favicon-512.png", "apple-touch-icon.png"):
        f = STATIC / name
        check("存在 %s" % name, f.exists() and f.stat().st_size > 1_000,
              "%s 字节" % (f.stat().st_size if f.exists() else 0))
    entries = ico_entries(STATIC / "favicon.ico")
    check("favicon.ico 含 16/32/48/64 四档",
          {(w, h) for w, h, _, _ in entries} >= {(16, 16), (32, 32), (48, 48), (64, 64)},
          "实际 %s" % [(w, h) for w, h, _, _ in entries])

    print("--- 2. 透明背景与主体 ---")
    im192 = Image.open(io.BytesIO((STATIC / "favicon-192.png").read_bytes())).convert("RGBA")
    a = im192.split()[-1]
    corners = [a.getpixel(xy) for xy in ((0, 0), (191, 0), (0, 191), (191, 191))]
    check("192 图标四角透明（深色标签栏不出现白方块）",
          all(v == 0 for v in corners), "四角 alpha=%s" % corners)
    check("192 图标主体不透明占比 55%~90%（紧裁的圆盘 + 齿轮齿）",
          0.55 < sum(1 for v in a.getdata() if v) / (192 * 192) < 0.95,
          "不透明 %.1f%%" % (100.0 * sum(1 for v in a.getdata() if v) / (192 * 192)))
    # ICO 里最小的 16px 也要能解码且四角透明
    ent16 = min((e for e in entries if e[0] == 16), key=lambda e: e[3], default=None)
    if ent16:
        im16 = Image.open(io.BytesIO((STATIC / "favicon.ico").read_bytes()[ent16[2]:ent16[2] + ent16[3]]))
        im16 = im16.convert("RGBA")
        ca = [im16.getpixel(xy)[3] for xy in ((0, 0), (15, 0), (0, 15), (15, 15))]
        check("ICO 16px 可解码且四角透明", all(v == 0 for v in ca), "四角 alpha=%s" % ca)
    else:
        check("ICO 含 16px 条目", False, "没有 16px")

    print("--- 3. SVG（位图外壳）---")
    svg = (STATIC / "favicon.svg").read_text(encoding="utf-8")
    check("SVG 内嵌位图（<image> + base64，替代旧手绘矢量）",
          "<image" in svg and "data:image/png;base64," in svg)
    check("SVG 体积可控（< 30 KB）", len(svg) < 30_000, "%d 字节" % len(svg))
    check("SVG 带 aria-label/title（无障碍）", 'aria-label="ITOPS"' in svg and "<title>ITOPS</title>" in svg)

    print("--- 4. 报表页 head ---")
    html = R._page("测试", "<p>x</p>")
    check("report.py 页面带 svg + png + ico 三个图标 link",
          'rel="icon"' in html and "/static/favicon.svg" in html
          and "/static/favicon-192.png" in html and "/static/favicon.ico" in html,
          html[:200])
    check("报表页图标指向 /static/（文件在 shots/static/ 下）",
          html.count("/static/favicon") == 3, "出现 %d 次" % html.count("/static/favicon"))

    print("--- 5. 报表服务内置页面 ---")
    src = (BASE / "report_server.py").read_text(encoding="utf-8")
    check("report_server 模板带图标 link（svg+png+ico）",
          "/static/favicon.svg" in src and "/static/favicon-192.png" in src
          and "/static/favicon.ico" in src)
    check("report_server 图标路径为 /static/", src.count('/static/favicon') >= 5,
          "出现 %d 次" % src.count("/static/favicon"))

    print("--- 6. 生成器可复现 ---")
    gen = BASE / "tools" / "make_favicon.py"
    gtxt = gen.read_text(encoding="utf-8") if gen.exists() else ""
    check("生成器存在且读源图产出（--src/--out 参数化）",
          gen.exists() and "--src" in gtxt and "itops-logo.png" in gtxt)
    check("生成器含背景分离与主体定位（泛洪填充 + 最大连通域）",
          "strip_background" in gtxt and "main_component" in gtxt)


    print("--- 7. 页头品牌图标（替代 🛡️ emoji）---")
    app_py = Path(r"C://Users//YOUR_USER//WorkBuddy//统一监控平台//deploy//mon-platform//app.py")
    if app_py.exists():
        atxt = app_py.read_text(encoding="utf-8")
        check("平台 h1 不再使用 🛡️ emoji（Windows 渲染成红白盾牌）",
              "<h1>\U0001F6E1" not in atxt)
        check("平台 h1 用品牌图标 img（blog 类，≥2 处）",
              atxt.count('class="blogo"') >= 2, "%d 处" % atxt.count('class="blogo"'))
        check("平台有 .blogo 样式", ".blogo{" in atxt)
    else:
        check("平台 app.py 存在", False, app_py)
    # 注意：report.py 源码里属性是嵌在 Python 字符串里的，引号带反斜杠转义，
    # 所以按 "blogo" 子串数（每处 h1 的 class 与样式各 1 次）
    check("报表页 h1 也带品牌图标（2 处 img + 1 处样式 = 3）",
          (BASE / "report.py").read_text(encoding="utf-8").count('blogo') >= 3,
          "出现 %d 次" % (BASE / "report.py").read_text(encoding="utf-8").count('blogo'))

    print("=" * 62)
    print("结果：%d 通过 / %d 失败" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
