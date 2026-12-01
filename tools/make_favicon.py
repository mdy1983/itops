# -*- coding: utf-8 -*-
"""从用户提供的 ITOPS 徽标图生成全套站点图标（favicon）。

来源：`static/brand/itops-logo.png`（1536×1536 白底：大圆盘 + 右侧探出的齿轮环 +
ITOPS 铭牌，四周点缀服务器组 / 心跳线 / 电路节点，右下角有「豆包AI生成」水印）。

产出（写进 `mon-platform/static/`，并复制给展厅报表站的 `static/`）：
    favicon.svg            现代浏览器优先（内嵌位图外壳，保证任意尺寸清晰）
    favicon.ico            多尺寸 ICO 16/32/48/64
    favicon-192.png        Android / PWA
    favicon-512.png
    apple-touch-icon.png   iOS 180×180（白底，iOS 对透明图会合成到黑底）
    _preview.png           深浅两种底色下的各尺寸预览（人工核对用）

处理要点（都是踩过坑的）：
  * **背景分离用「泛洪填充」而不是全局阈值**：圆盘内部是很浅的蓝白渐变，
    按「像素接近白色就算背景」会把盘内浅色也吃掉，几何测量全乱；
    从四边 floodfill 只清除「与边缘相连的白」，盘内浅色被深色轮廓包住不受影响
  * **主体用「最大连通域」**：卫星元素（服务器组 / 心跳线 / 电路）与主体之间有空隙，
    取最大连通域的包围盒就能把水印和卫星一起排除，不会出现「半截服务器」残片
  * **小尺寸图标只锐化 RGB 不动 alpha**：UnsharpMask 会作用到所有通道，
    在透明边缘产生振铃（16px 角落出现 alpha≈100 的灰点）
"""
import argparse
import base64
import io
import struct
import sys
from collections import deque
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

HERE = Path(__file__).resolve().parent
DEF_SRC = HERE.parent / "static" / "brand" / "itops-logo.png"
DEF_OUT = HERE.parent / "static"

ICO_SIZES = (16, 32, 48, 64)
WHITE_MIN = 240        # 「近白」判定（背景是 252~254 的纯白）
FLOOD_THRESH = 16      # 泛洪容差：只吃接近纯白的像素，避免啃掉边缘抗锯齿
LABEL_SCALE = 4        # 连通域标记的降采样倍数（1536/4=384，足以分辨卫星与主体）


# --------------------------------------------------------------------------
# 背景分离与主体定位
# --------------------------------------------------------------------------
def strip_background(img: Image.Image) -> Image.Image:
    """把「与画面边缘相连的近白像素」变透明（返回 RGBA）。

    坑（2026-09-24 踩过）：不能用全局「接近白就算背景」—— 圆盘内部是很浅的
    蓝白渐变，会被误判成背景，导致主体包围盒测量全乱、边缘切进卫星元素。
    泛洪填充只清「与边缘连通的白」，盘内浅色被轮廓包住、不受影响。
    """
    rgb = img.convert("RGB").copy()
    w, h = rgb.size
    sentinel = (255, 0, 255)             # 原图没有洋红，可安全当哨兵色
    seeds = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1),
             (w // 2, 0), (w // 2, h - 1), (0, h // 2), (w - 1, h // 2)]
    for seed in seeds:
        # 逐通道判断要用 min()：元组的 >= 是字典序比较，不是逐通道比较
        if min(rgb.getpixel(seed)) >= WHITE_MIN:
            ImageDraw.floodfill(rgb, seed, sentinel, thresh=FLOOD_THRESH)
    arr = np.asarray(rgb)
    alpha = np.where((arr == np.array(sentinel)).all(axis=2), 0, 255).astype(np.uint8)
    out = img.convert("RGBA")
    out.putalpha(Image.fromarray(alpha))
    return out


def main_component(alpha: np.ndarray, scale: int = LABEL_SCALE) -> tuple:
    """最大连通域 → (包围盒, 全分辨率保留掩码)。

    主体（圆盘 + 齿轮 + 铭牌）是一整块；服务器组 / 心跳线 / 电路节点 / 水印
    都是独立小块 —— 只保留最大块，卫星不会被切成残片带进图标。
    在 1/scale 分辨率上做 BFS 标记（1536/4=384²，纯 Python 也够快）；
    掩码按最近邻放大回原分辨率（连通域之间有大片空白，±scale 像素误差无影响）。
    """
    small = alpha[::scale, ::scale] > 127
    h, w = small.shape
    seen = np.zeros_like(small, dtype=bool)
    best, best_n = None, 0
    for sy in range(h):
        for sx in range(w):
            if not small[sy, sx] or seen[sy, sx]:
                continue
            q = deque([(sy, sx)])
            seen[sy, sx] = True
            comp = [(sy, sx)]
            while q:
                y, x = q.popleft()
                for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                    if 0 <= ny < h and 0 <= nx < w and small[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        q.append((ny, nx))
                        comp.append((ny, nx))
            if len(comp) > best_n:
                best_n = len(comp)
                best = comp
    if not best:
        raise SystemExit("图里找不到主体内容")
    keep_small = np.zeros_like(small, dtype=bool)
    for y, x in best:
        keep_small[y, x] = True
    keep = np.repeat(np.repeat(keep_small, scale, axis=0), scale, axis=1)[:alpha.shape[0],
                                                                         :alpha.shape[1]]
    ys = [p[0] for p in best]
    xs = [p[1] for p in best]
    bbox = (min(ys) * scale, max(ys) * scale + scale - 1,
            min(xs) * scale, max(xs) * scale + scale - 1)
    return bbox, keep


def square_crop(box: tuple, img_size: tuple, pad_ratio: float = 0.03) -> tuple:
    """把包围盒扩成带留白的正方形（并夹到图像范围内）。"""
    y0, y1, x0, x1 = box
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    side = int(round(max(x1 - x0 + 1, y1 - y0 + 1) * (1 + pad_ratio * 2)))
    nx, ny = int(round(cx - side / 2)), int(round(cy - side / 2))
    return (max(0, nx), max(0, ny), min(img_size[0], nx + side), min(img_size[1], ny + side))


# --------------------------------------------------------------------------
# 产出
# --------------------------------------------------------------------------
def resized(img: Image.Image, size: int) -> Image.Image:
    """按尺寸缩放：小图标 LANCZOS + 只对 RGB 锐化（alpha 原样保留）。

    坑（2026-09-24 踩过）：UnsharpMask 作用于**所有通道包括 alpha**，
    在透明边缘产生振铃 → 16px 图标角落出现 alpha≈100 的灰点。
    """
    out = img.resize((size, size), Image.LANCZOS)
    if size <= 48:
        r, g, b, a = out.split()
        rgb = Image.merge("RGB", (r, g, b)).filter(
            ImageFilter.UnsharpMask(radius=0.8, percent=70, threshold=2))
        out = Image.merge("RGBA", (*rgb.split(), a))
    return out


def squeeze(img: Image.Image, colors: int) -> Image.Image:
    """调色板量化（保留透明通道）。渐变插画掉到 256 色肉眼看不出差别，体积小一大半。"""
    return img.convert("RGBA").quantize(colors=colors, method=Image.FASTOCTREE,
                                        dither=Image.FLOYDSTEINBERG)


def write_ico(path: Path, images: dict) -> None:
    """手写 ICO 容器（每档尺寸可以来自不同处理，PIL 的 ICO 写出做不到这一点）。"""
    entries = []
    for size in sorted(images):
        buf = io.BytesIO()
        images[size].save(buf, format="PNG", optimize=True)
        entries.append((size, buf.getvalue()))
    header = struct.pack("<HHH", 0, 1, len(entries))
    offset = len(header) + 16 * len(entries)
    dirs, blobs = b"", b""
    for size, data in entries:
        dim = 0 if size >= 256 else size
        dirs += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset)
        blobs += data
        offset += len(data)
    path.write_bytes(header + dirs + blobs)


def svg_wrap(png: Image.Image, size: int, name: str = "ITOPS") -> str:
    """把位图包进 SVG（现代浏览器取用；保证 `rel=icon type=image/svg+xml` 有效）。"""
    buf = io.BytesIO()
    png.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"'
        ' viewBox="0 0 %d %d" width="%d" height="%d" role="img" aria-label="%s">\n'
        '  <title>%s</title>\n'
        '  <image width="%d" height="%d" xlink:href="data:image/png;base64,%s"/>\n'
        '</svg>\n' % (size, size, size, size, name, name, size, size, b64)
    )


def make_preview(images: dict, path: Path) -> None:
    """深浅两种底色下并排展示各尺寸，便于人工核对。"""
    pads = [64, 48, 32, 16]
    gap, pad_top, cell = 14, 26, 64
    width = gap + cell * len(pads) + gap * (len(pads) - 1) + gap
    height = pad_top + cell + gap + 26 + cell + gap
    img = Image.new("RGB", (width, height), (255, 255, 255))
    d = ImageDraw.Draw(img)
    d.rectangle([0, pad_top + cell + gap, width, height], fill=(17, 24, 39))
    for i, s in enumerate(pads):
        x = gap + i * (cell + gap)
        img.paste(images[s], (x + (cell - s) // 2, pad_top + (cell - s) // 2), images[s])
        img.paste(images[s], (x + (cell - s) // 2,
                              pad_top + cell + gap + 26 + (cell - s) // 2), images[s])
        d.text((x + 2, pad_top - 18), "%dpx" % s, fill=(60, 60, 60))
        d.text((x + 2, pad_top + cell + gap + 6), "%dpx" % s, fill=(200, 200, 200))
    img.save(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(DEF_SRC), help="源徽标图（默认 static/brand/itops-logo.png）")
    ap.add_argument("--out", default=str(DEF_OUT), help="输出目录（默认 mon-platform/static）")
    ap.add_argument("--pad", type=float, default=0.03, help="主体外留白比例（默认 0.03）")
    args = ap.parse_args()

    src, out = Path(args.src), Path(args.out)
    if not src.exists():
        sys.exit("找不到源图：%s" % src)
    out.mkdir(parents=True, exist_ok=True)

    im = Image.open(src).convert("RGB")
    print("源图 %s  %dx%d" % (src.name, im.width, im.height))

    clean_full = strip_background(im)
    alpha = np.asarray(clean_full.split()[-1]).copy()
    print("  泛洪去背景: %.1f%% 像素变透明" % (100.0 * (alpha == 0).mean()))
    box, keep = main_component(alpha)
    print("  主体（最大连通域）包围盒: y %d~%d  x %d~%d  (%dx%d)"
          % (box[0], box[1], box[2], box[3], box[3] - box[2] + 1, box[1] - box[0] + 1))
    # 抹掉主体以外的像素：裁切框里可能混进卫星元素的残片（踩过：左边缘 400 个
    # 半截服务器像素）。掩码是 /4 网格最近邻放大，连通域之间有大片空白，无边界风险
    removed = int(((alpha > 0) & ~keep).sum())
    alpha = np.where(keep, alpha, 0).astype(np.uint8)
    print("  抹掉主体以外的孤立元素: %d 像素（卫星 / 水印）" % removed)
    clean_full.putalpha(Image.fromarray(alpha))
    cbox = square_crop(box, im.size, args.pad)
    clean = clean_full.crop(cbox)
    print("  裁切为正方形: %s（%dx%d）" % (cbox, clean.width, clean.height))
    a2 = np.asarray(clean.split()[-1])
    op = a2 > 8
    ys = np.where(op.any(axis=1))[0]
    xs = np.where(op.any(axis=0))[0]
    edge = (int(ys.min()), clean.height - 1 - int(ys.max()),
            int(xs.min()), clean.width - 1 - int(xs.max()))
    print("  主体到四边距离: 上 %d 下 %d 左 %d 右 %d（应全部 > 0，否则有元素被切）" % edge)

    imgs = {s: resized(clean, s) for s in ICO_SIZES + (180, 192, 512)}
    write_ico(out / "favicon.ico", {s: imgs[s] for s in ICO_SIZES})
    squeeze(imgs[192], 256).save(out / "favicon-192.png", optimize=True)
    squeeze(imgs[512], 256).save(out / "favicon-512.png", optimize=True)
    # iOS：白底 + 内边距（iOS 自己裁圆角；透明图会被合成到黑底，不好看）
    ios = Image.new("RGB", (180, 180), (255, 255, 255))
    inner = resized(clean, 144)
    ios.paste(inner, (18, 18), inner)
    ios.save(out / "apple-touch-icon.png", optimize=True)
    # SVG 只是「让 rel=icon type=image/svg+xml 仍然有效」的外壳：内嵌 128px 小图
    # （256px 内嵌后 135KB，对 favicon 来说太重）
    (out / "favicon.svg").write_text(
        svg_wrap(squeeze(resized(clean, 128), 128), 128), encoding="utf-8")
    make_preview(imgs, out / "_preview.png")

    print("\n产出（%s）：" % out)
    for name in ("favicon.svg", "favicon.ico", "favicon-192.png", "favicon-512.png",
                 "apple-touch-icon.png", "_preview.png"):
        f = out / name
        print("  %-22s %8d 字节" % (name, f.stat().st_size))
    return 0


if __name__ == "__main__":
    sys.exit(main())
