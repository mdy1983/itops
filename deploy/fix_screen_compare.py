# -*- coding: utf-8 -*-
"""修复「上一轮/本轮」对比被误看成两块不同屏幕（2026-11-10）。

根因说明：ls14 在 14:28~14:35 被切到了「机器人智能调度平台」画面，
14:45 切回自己的「设备预测性维护」，两帧确实是同一块屏，配对本身没错；
但报表没有任何来源标注，且彩色 prev 快照缺少来源/新鲜度校验，
极端情况下会拿隔夜或别的屏的画面当「上一轮」。

改动：
  * vnc_monitor.py：彩色快照写 meta（slug/index/time），读取时校验同源同屏且未超时；
    record 里带 prev_time/prev_slug。
  * report.py：对比图标注「目标 slug + 屏号 + 时间」，并注明两帧为同一块屏。
  * 重新渲染今天含 big_change 的 report.html，让改动立即可见。
"""
import ast
import io
import json
import shutil
import time
from pathlib import Path

BASE = Path(r"C:\Users\YOUR_USER\WorkBuddy\展厅监控")
VM = BASE / "vnc_monitor.py"
RP = BASE / "report.py"
STAMP = int(time.time())


def sub1(s, old, new, tag):
    n = s.count(old)
    assert n == 1, "%s: 期望 1 处，实际 %d" % (tag, n)
    return s.replace(old, new)


for p in (VM, RP):
    shutil.copy2(p, str(p) + ".bak-screencmp-%d" % STAMP)
    print("[BAK]", p.name)

# ---------------- vnc_monitor.py ----------------
v = io.open(VM, encoding="utf-8").read()

v = sub1(v,
    '                # 读取上一轮的彩色快照（要在覆盖前读！），供变化对比图用\n'
    '                prev_jpg_img = None\n'
    '                prev_jpg_path = prev_crops_dir / f"{target_slug(target)}_{idx}.jpg"\n'
    '                if prev_jpg_path.exists():\n'
    '                    try:\n'
    '                        prev_jpg_img = Image.open(prev_jpg_path).convert("RGB")\n'
    '                    except Exception:\n'
    '                        prev_jpg_img = None\n',
    '                # 读取上一轮的彩色快照（要在覆盖前读！），供变化对比图用。\n'
    '                # 必须校验「来源 + 新鲜度」：旧版只按文件名取，停机/隔夜/信号源\n'
    '                # 切换后会拿到过期甚至别的屏的画面，报表看起来像串屏。\n'
    '                prev_jpg_img = None\n'
    '                prev_meta = None\n'
    '                prev_jpg_path = prev_crops_dir / f"{target_slug(target)}_{idx}.jpg"\n'
    '                prev_meta_path = prev_crops_dir / f"{target_slug(target)}_{idx}.json"\n'
    '                if prev_jpg_path.exists() and prev_meta_path.exists():\n'
    '                    try:\n'
    '                        meta = json.loads(prev_meta_path.read_text(encoding="utf-8"))\n'
    '                        age = (now - dt.datetime.fromisoformat(meta["time"])).total_seconds()\n'
    '                        if (meta.get("slug") == target_slug(target)\n'
    '                                and int(meta.get("index", -1)) == idx\n'
    '                                and 0 <= age <= max_gap):\n'
    '                            prev_jpg_img = Image.open(prev_jpg_path).convert("RGB")\n'
    '                            prev_meta = meta\n'
    '                    except Exception:\n'
    '                        prev_jpg_img = None\n',
    "vm.read")

v = sub1(v,
    '                        snap = crop_img.copy()\n'
    '                        snap.thumbnail((640, 640))\n'
    '                        snap.convert("RGB").save(prev_jpg_path, quality=70)\n'
    '                    except Exception:\n'
    '                        pass\n',
    '                        snap = crop_img.copy()\n'
    '                        snap.thumbnail((640, 640))\n'
    '                        snap.convert("RGB").save(prev_jpg_path, quality=70)\n'
    '                        prev_meta_path.write_text(\n'
    '                            json.dumps({"slug": target_slug(target), "index": idx,\n'
    '                                        "time": now.isoformat(timespec="seconds"),\n'
    '                                        "target": name}, ensure_ascii=False),\n'
    '                            encoding="utf-8")\n'
    '                    except Exception:\n'
    '                        pass\n',
    "vm.write")

v = sub1(v,
    '                    "prev_image": prev_image,\n'
    '                    "cur_image": cur_image,\n',
    '                    "prev_image": prev_image,\n'
    '                    "cur_image": cur_image,\n'
    '                    "prev_time": (prev_meta or {}).get("time", ""),\n'
    '                    "prev_slug": (prev_meta or {}).get("slug", ""),\n',
    "vm.rows")

io.open(VM, "w", encoding="utf-8").write(v)
ast.parse(io.open(VM, encoding="utf-8").read())
print("[OK] vnc_monitor.py patched + ast")

# ---------------- report.py ----------------
r = io.open(RP, encoding="utf-8").read()

r = sub1(r,
    '        if prev_img and cur_img:\n'
    '            # 画面变化异常：上一轮、本轮两张独立截图并排展示\n'
    '            img_html = (\n'
    '                f\'<a href="./{_e(prev_img)}" target="_blank">\'\n'
    '                f\'<img class="thumb" src="./{_e(prev_img)}" style="max-width:260px" \'\n'
    '                f\'alt="屏{s.get("index")} 上一轮"></a>\'\n'
    '                f\'<div class="detail" style="text-align:center">上一轮</div>\'\n'
    '                f\'<a href="./{_e(cur_img)}" target="_blank">\'\n'
    '                f\'<img class="thumb" src="./{_e(cur_img)}" style="max-width:260px" \'\n'
    '                f\'alt="屏{s.get("index")} 本轮"></a>\'\n'
    '                f\'<div class="detail" style="text-align:center">本轮</div>\'\n'
    '            )\n',
    '        if prev_img and cur_img:\n'
    '            # 画面变化异常：上一轮、本轮两张独立截图并排展示。\n'
    '            # 明确标注「目标 + 屏号 + 时间」：两帧内容可能差很大（页面/信号源切换），\n'
    '            # 不标注容易被误看成两块不同屏幕的截图。\n'
    '            slug = _e(rec.get("slug") or "")\n'
    '            sidx = _e(str(s.get("index") or ""))\n'
    '            ptxt = _e((s.get("prev_time") or "")[:19].replace("T", " "))\n'
    '            ctxt = _e((rec.get("time") or "")[:19])\n'
    '            img_html = (\n'
    '                f\'<a href="./{_e(prev_img)}" target="_blank">\'\n'
    '                f\'<img class="thumb" src="./{_e(prev_img)}" style="max-width:260px" \'\n'
    '                f\'alt="{slug} 屏{sidx} 上一轮"></a>\'\n'
    '                f\'<div class="detail" style="text-align:center">\'\n'
    '                f\'上一轮 · {slug} 屏{sidx}{(" · " + ptxt) if ptxt else ""}</div>\'\n'
    '                f\'<a href="./{_e(cur_img)}" target="_blank">\'\n'
    '                f\'<img class="thumb" src="./{_e(cur_img)}" style="max-width:260px" \'\n'
    '                f\'alt="{slug} 屏{sidx} 本轮"></a>\'\n'
    '                f\'<div class="detail" style="text-align:center">\'\n'
    '                f\'本轮 · {slug} 屏{sidx}{(" · " + ctxt) if ctxt else ""}</div>\'\n'
    '                \'<div class="detail" style="text-align:center;margin-top:6px">\'\n'
    '                \'两帧均为同一块屏；画面内容不同表示页面/信号源切换</div>\'\n'
    '            )\n',
    "rp.img")

io.open(RP, "w", encoding="utf-8").write(r)
ast.parse(io.open(RP, encoding="utf-8").read())
print("[OK] report.py patched + ast")

# ---------------- 重新渲染今天含 big_change 的详情报表 ----------------
import sys
sys.path.insert(0, str(BASE))
import report  # noqa: E402

rerendered = []
for rec_file in sorted((BASE / "shots" / "2026-11-10").glob("*/record.json")):
    try:
        rec = json.loads(rec_file.read_text(encoding="utf-8"))
    except Exception:
        continue
    if not any(s.get("prev_image") and s.get("cur_image") for s in rec.get("screens", [])):
        continue
    report.write_record(rec_file.parent, rec)
    rerendered.append(rec_file.parent.name)
print("[OK] rerendered:", rerendered)
print("DONE")
