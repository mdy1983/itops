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

# 统一监控平台（Linux 端与平台同机，地址/令牌优先取 config.json 的 platform 段）
PLATFORM = "http://192.0.2.200:8080"
TOKEN = "YOUR_PLATFORM_UPLOAD_TOKEN"
TIMEOUT = 60


def platform_target() -> tuple:
    """返回 (上报地址, 令牌)。"""
    p = (load_local_cfg().get("platform") or {})
    return (str(p.get("url") or PLATFORM).rstrip("/"),
            str(p.get("token") or TOKEN))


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
                   "host": t.get("host", ""), "screens": screens}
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
        base, token = platform_target()
        r = requests.post(f"{base}/api/upload", data=data, files=files or None,
                          headers={"X-Token": token}, timeout=TIMEOUT)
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


def push(cfg: dict | None = None, force: bool = False, dry: bool = False,
         only_slug: str = "", quiet: bool = False) -> tuple:
    """上报新轮次，返回 (成功数, 总数)。巡检进程直接调用这个。"""
    cfg = cfg or load_local_cfg()
    state = load_state()
    items = collect_uploads(cfg, state, force)
    if only_slug:
        items = [i for i in items if i["slug"] == only_slug]
    if not items:
        if not quiet:
            print("没有需要上报的新轮次")
        return 0, 0
    if not quiet:
        print(f"待上报 {len(items)} 个目标：")
    ok = 0
    for it in items:
        if post_item(it, dry):
            ok += 1
            if not dry:
                state[it["slug"]] = {
                    "last_time": it["when"],
                    "reported_at": dt.datetime.now().isoformat(timespec="seconds")}
    if not dry:
        save_state(state)
    if not quiet:
        print(f"完成：{ok}/{len(items)} 成功")
    return ok, len(items)


def _acquire_lock(wait_seconds: float = 180.0) -> bool:
    """上报单实例锁：避免与计划任务的上报并发导致漏传。

    ⚠ 2026-11-16「立即截取」实测踩到：立即上报与计划任务撞车，两个进程同时
    读改写 platform_report_state.json → 一组 24 张图只传了 1 个（rc=1）。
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
    args = ap.parse_args()

    if not args.dry_run and not _acquire_lock(180.0):
        print("已有另一个上报进程在运行，本次跳过（避免状态文件互相覆盖）")
        return 0
    ok, total = push(force=args.force, dry=args.dry_run, only_slug=args.slug)
    if total == 0:
        return 0
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main())
