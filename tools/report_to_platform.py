# -*- coding: utf-8 -*-
"""report_to_platform.py — 把展厅大屏巡检结果上报到统一监控平台

配套服务器端：192.0.2.200 的 mon-platform（/api/upload）
  * 各屏状态（正常/异常 + 判定依据）→ MySQL device_status
  * 异常屏截图 + 每轮状态总览图 → 服务器目录 /data/mon-shots/<日期>/<目标_时间>/
  * 异常 → alert_event（恢复后自动 resolved）
  * 服务器侧统一保留 7 天（截图文件 + 数据库记录一起清）

设计：与巡检解耦（不侵入 vnc_monitor.py），由独立计划任务每 5 分钟跑一次；
      只上报「比上次更新」的轮次，避免重复上传图片。

用法：
    python report_to_platform.py            # 增量上报
    python report_to_platform.py --force    # 忽略已上报标记，重传最近一轮
    python report_to_platform.py --dry-run  # 只打印将要上传的内容
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

SHOTS = BASE_DIR / "shots"
DATA = BASE_DIR / "data"
STATE_PATH = DATA / "platform_report_state.json"

# 统一监控平台
PLATFORM = "http://192.0.2.200:8080"
TOKEN = "YOUR_PLATFORM_UPLOAD_TOKEN"
TIMEOUT = 60


def load_local_cfg() -> dict:
    try:
        return json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


# 平台「设备管理 → 展厅大屏」页面要展示「每块屏到底监控什么」，
# 这份清单只有采集机知道（配置在采集机本地 config.json），
# 所以随每轮上报一起推给平台（payload["watch"]）。
#
# 检测项语义与 vnc_monitor / monitor_detect 保持一致：
#   * 黑屏(no_page) / 空白页(blank) / 登录页(login) / 崩溃(crash) /
#     内容缺失(low_content) —— 基础检测，任何屏都开着
#   * 画面变化(big_change)  —— 全局 change_alert 且该屏未单独关掉
#   * 全屏(fullscreen)      —— 仅对配了 detection.fullscreen_check 的屏
#   * 滑动测试(scroll)      —— 仅对配了 scroll_check 的屏
# 基础检测项：任何屏都开着（与 monitor_detect 的判定顺序一致）
BASE_CHECKS = ["no_page", "blank", "login", "crash", "low_content"]


def watch_summary(cfg: dict, target: dict) -> dict:
    """算出「这块屏监控什么」，供平台设备管理页展示。"""
    det = dict(cfg.get("detection") or {})
    det.update(target.get("detection") or {})   # 目标级浅覆盖（同 _merged_detect_cfg）

    checks = list(BASE_CHECKS)
    if det.get("change_alert", True):
        checks.append("big_change")
    if det.get("fullscreen_check"):
        checks.append("fullscreen")

    sc = target.get("scroll_check") or {}
    scroll_times = list(sc.get("times") or [])

    alert_kinds = target.get("alert_kinds")
    refresh = list((cfg.get("auto_refresh") or {}).get("kinds") or [])
    click = list((cfg.get("auto_refresh") or {}).get("click_kinds") or [])

    notes = []
    fnote = (target.get("detection") or {}).get("fullscreen_note")
    if fnote:
        notes.append(str(fnote))

    return {
        "checks": checks,
        "scroll_times": scroll_times,
        "alert_kinds": list(alert_kinds) if isinstance(alert_kinds, list) and alert_kinds else [],
        "refresh": refresh,
        "click": click,
        "screens": int(target.get("screens") or 1),
        "resolution": "%sx%s" % (target.get("screen_width") or "?", target.get("screen_height") or "?"),
        "ocr": bool(det.get("run_ocr", True)),
        "notes": notes,
    }


def save_state(st: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def latest_record(slug: str):
    """取某目标最新一轮的 record.json（按目录名时间戳）。"""
    cands = sorted(SHOTS.glob(f"*/*{slug}_*/record.json"))
    if not cands:
        return None, None
    p = cands[-1]
    try:
        return p, json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None, None


def collect_uploads(cfg: dict, state: dict, force: bool):
    """产出待上报项：[{slug, name, when, payload, files:[(rel, local_path)]}]"""
    out = []
    today = dt.date.today().strftime("%Y-%m-%d")
    for t in cfg.get("targets", []):
        if not t.get("enabled", True):
            continue
        slug = t.get("slug") or ""
        if not slug:
            continue
        rp, rec = latest_record(slug)
        if not rec:
            continue
        when = rec.get("time") or ""
        last = (state.get(slug) or {}).get("last_time", "")
        if not force and when and when <= last:
            continue
        day_dir = rp.parent
        rel_dir = f"{day_dir.parent.name}/{day_dir.name}"
        screens, files = [], []
        for s in rec.get("screens", []):
            status = (s.get("status") or "ok").lower()
            item = {"index": s.get("index"), "status": status,
                    "status_label": (s.get("detail") or "")[:120],
                    "detail": s.get("detail") or ""}
            img = s.get("image") or ""
            if status != "ok" and img and (day_dir / img).exists():
                rel = f"{rel_dir}/{img}"
                files.append((rel, day_dir / img))
                item["shot"] = rel
            screens.append(item)
        # 每轮状态总览图（正常也传，用于回溯画面）
        if (day_dir / "report.png").exists():
            files.append((f"{rel_dir}/report.png", day_dir / "report.png"))
        payload = {"target": slug, "name": t.get("name") or slug, "time": when,
                   "host": t.get("host", ""), "screens": screens,
                   "watch": watch_summary(cfg, t)}
        out.append({"slug": slug, "name": t.get("name"), "when": when,
                    "payload": payload, "files": files})
    return out


def post_item(item, dry=False) -> bool:
    if dry:
        print(f"  [dry] {item['name']}（{item['slug']}）{item['when']}："
              f"{len(item['payload']['screens'])} 屏，{len(item['files'])} 个文件")
        for rel, _ in item["files"]:
            print("         ↑", rel)
        return True
    files = []
    handles = []
    try:
        for rel, path in item["files"]:
            fh = open(path, "rb")
            handles.append(fh)
            files.append(("files", (rel, fh, "image/png")))
        data = {"payload": json.dumps(item["payload"], ensure_ascii=False)}
        r = requests.post(f"{PLATFORM}/api/upload", data=data, files=files or None,
                          headers={"X-Token": TOKEN}, timeout=TIMEOUT)
        if r.status_code == 200 and r.json().get("ok"):
            res = r.json()
            print(f"  ✅ {item['name']}：{len(item['payload']['screens'])} 屏 → "
                  f"状态 {res.get('status')}，上传 {len(res.get('saved_files') or [])} 图")
            return True
        print(f"  ❌ {item['name']} 上报失败：HTTP {r.status_code} {r.text[:200]}")
        return False
    except Exception as exc:
        print(f"  ❌ {item['name']} 上报异常：{exc}")
        return False
    finally:
        for fh in handles:
            try:
                fh.close()
            except Exception:
                pass


def _acquire_lock(wait_seconds: float = 180.0) -> bool:
    """上报单实例锁：避免与计划任务的上报并发导致漏传。

    ⚠ 2026-11-16「立即截取」实测踩到：立即截取结束（17:28:48）与计划任务
    的 5 分钟周期上报撞车，两个进程同时读改写 platform_report_state.json，
    互相覆盖 → 一组 24 个目标只传了 1 个（rc=1）。
    """
    import os as _os
    lock = DATA / "report_upload.lock"
    deadline = dt.datetime.now() + dt.timedelta(seconds=wait_seconds)
    while True:
        try:
            fd = _os.open(str(lock), _os.O_CREAT | _os.O_EXCL | _os.O_WRONLY)
            _os.write(fd, str(_os.getpid()).encode("ascii"))
            _os.close(fd)
            return True
        except FileExistsError:
            # 残留锁：进程已不存在超过 10 分钟 → 当作陈旧锁清掉
            try:
                age = dt.datetime.now() - dt.datetime.fromtimestamp(lock.stat().st_mtime)
                if age > dt.timedelta(minutes=10):
                    lock.unlink(missing_ok=True)
                    continue
            except Exception:
                pass
            if dt.datetime.now() > deadline:
                return False
            time.sleep(2.0)
        except Exception:
            return True      # 锁机制异常时不要挡住上报


def _release_lock() -> None:
    try:
        (DATA / "report_upload.lock").unlink(missing_ok=True)
    except Exception:
        pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="忽略已上报标记")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--slug", default="", help="只上报指定目标")
    ap.add_argument("--lock-wait", type=float, default=180.0,
                    help="等待上报锁的秒数（默认 180）")
    args = ap.parse_args()

    if not args.dry_run and not _acquire_lock(args.lock_wait):
        print("已有另一个上报进程在运行，本次跳过（避免状态文件互相覆盖）")
        return 0
    try:
        return _run(args)
    finally:
        if not args.dry_run:
            _release_lock()


def _run(args) -> int:
    cfg = load_local_cfg()
    state = load_state()
    items = collect_uploads(cfg, state, args.force)
    if args.slug:
        items = [i for i in items if i["slug"] == args.slug]
    if not items:
        print("没有需要上报的新轮次")
        return 0
    print(f"待上报 {len(items)} 个目标：")
    ok = 0
    for it in items:
        if post_item(it, args.dry_run):
            ok += 1
            if not args.dry_run:
                state[it["slug"]] = {"last_time": it["when"],
                                     "reported_at": dt.datetime.now().isoformat(timespec="seconds")}
    if not args.dry_run:
        save_state(state)
    print(f"完成：{ok}/{len(items)} 成功")
    return 0 if ok == len(items) else 1


if __name__ == "__main__":
    sys.exit(main())
