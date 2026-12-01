# -*- coding: utf-8 -*-
"""eventlog_monitor.py — 播控电脑 Windows 事件日志监控（硬件错误 + Chrome 错误）。

需求（2026-09-23）：监控 192.0.2.20 的系统日志，把「硬件」和「Google 浏览器」
的错误日志取出来；**同一错误在 1 天内超过 2 次就告警**。

实现（两层分工）：
- **采集**：`eventlog_fetch.ps1`（独立计划任务「展厅播控事件日志采集」，每 30 分钟）
  用 Get-WinEvent -ComputerName（DCOM/RPC，对端 WinRM 未开）拉 System/Application
  的严重+错误级事件，转 JSON 落 data/eventlog_events.json（含 error 字段）。
  凭据来自 config.json → eventlog.targets[].user/pwd。
- **聚合告警**（本模块，挂在巡检循环里）：读上面那份 JSON → 分类（hardware/chrome）→
  指纹聚合 → 24h 窗口计数 → 达标且未冷却 → 发一条聚合钉钉卡。python 不直接调
  powershell（本机安全策略限制交互链路，运行时也解耦）。
- 分类：
    hardware —— provider 命中白名单正则（WHEA / disk / Kernel-Power / Kernel-PnP /
                volmgr / ntfs / acpi / 存储驱动 …）；Kernel-Power 41 = 意外断电
                （2026-09-23 bs3 关机就是这类，必须纳入）
    chrome   —— provider 含 Chrome/Google；或 provider 是 Application Error /
                Windows Error Reporting / .NET Runtime 且消息含 chrome.exe
    其余忽略（Windows 噪音太多，只关心用户点名的两类）
- 指纹 = (分类, provider小写, 事件ID, 规范化消息前100字)；规范化把数字替换成 #，
  这样「同一错误只是参数不同」也能聚成一条。
- 同一指纹在 24h 滚动窗口内出现 ≥ min_count(默认3，即"超过2次") → 告警；
  同一指纹 alert_cooldown_hours(24) 内只发一次，state 记在 data/eventlog_state.json
  （独立文件，不混进巡检 state.json，避免被巡检的读写覆盖）。
- 一次扫描最多发**一条**聚合告警卡（默认最多列 8 类），不按指纹逐条轰炸。
- **忽略规则** `eventlog.ignore_rules`（2026-09-25 加）：已知无害的噪音事件（如 NetBT 4321
  「工作组主浏览器名称争抢」）按 provider_re / event_ids / message_re 匹配后**不参与告警**，
  但在告警卡末尾注明「已抑制 N 条」，且**平台上报仍是全量**（平台展示不受影响）。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATE_FILE = BASE / 'data' / 'eventlog_state.json'
import logging
log = logging.getLogger("eventlog")
FETCH_FILE = BASE / 'data' / 'eventlog_events.json'   # PS 采集器落盘

DEFAULTS = {
    "enabled": True,
    "window_hours": 24,             # 统计窗口（需求：1 天内）
    "min_count": 3,                 # 「超过 2 次」→ ≥3 次才告警
    "scan_interval_minutes": 30,    # 扫描间隔（挂巡检循环节流）
    "alert_cooldown_hours": 24,     # 同一指纹 24h 内只告警一次
    "max_items_per_alert": 8,       # 一条告警卡最多列几类
    # 硬件类 provider 白名单（忽略大小写）；按需增删
    "hardware_provider_re": (r"whea-logger|^disk$|^ntfs$|volmgr|volsnap|kernel-pnp|"
                             r"kernel-power|acpi|iaStor|stornvme|nvme|^pci|"
                             r"hardware|e1dexpress|netwtw|^usb|disk space"),
    "targets": [],                  # [{name, host, user, pwd}]
    # 已知无害噪音：命中后不计入告警（仍在卡片末尾注明；平台上报不受影响）
    # 每项 = {provider_re, event_ids?(可选), message_re?(可选), reason}
    "ignore_rules": [],
}

# Chrome / Google 相关（provider 直接命中，或 Application 崩溃类事件的消息里命中）
_CHROME_RE = re.compile(r"chrome|google", re.I)
# Application 日志里的"程序崩溃"三件套（消息含 chrome.exe 才归 Chrome）
_APP_ERR_PROVIDERS = {"application error", "windows error reporting", ".net runtime"}


def read_results() -> list:
    """读 PS 采集器落盘的 data/eventlog_events.json。

    返回 [{name, host, at, error, events:[{log,t,p,i,m}]}]；
    文件不存在/解析失败 → 空列表（上层记为采集错误）。
    """
    try:
        raw = FETCH_FILE.read_text(encoding='utf-8-sig', errors='replace').strip()
    except OSError:
        return []
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):        # ConvertTo-Json 单对象时不是数组
        data = [data]
    return data if isinstance(data, list) else []


def _push_platform(cfg: dict) -> None:
    """把最新一轮采集结果上报到 IT 统一运维平台（展厅 → 事件日志页）。

    失败只打日志，不影响本地采集与告警（平台侧拉不到时页面显示"暂无数据"）。
    """
    if not FETCH_FILE.exists():
        return
    try:
        raw = FETCH_FILE.read_text(encoding='utf-8-sig')
        payload = json.loads(raw)
    except Exception as exc:
        log.warning("事件日志上报：读取本地结果失败 %s", exc)
        return
    pf = (cfg.get("platform") or {})
    if not pf.get("enabled", True) or not pf.get("url"):
        return
    url = str(pf["url"]).rstrip("/") + "/api/exhibition/eventlog"
    try:
        import requests
        r = requests.post(url, json=payload, timeout=20,
                          headers={"X-Token": str(pf.get("token") or "")})
        j = r.json()
        if j.get("ok"):
            log.info("[事件日志] 已上报平台：%s 接收 %s 条", pf["url"], j.get("received"))
        else:
            log.warning("[事件日志] 平台上报被拒：%s", json.dumps(j, ensure_ascii=False)[:160])
    except Exception as exc:
        log.warning("[事件日志] 平台上报失败（不影响采集）：%s", exc)


def load_config(cfg: dict) -> dict:
    """合并 config.json → eventlog 段与默认值。"""
    ec = dict(DEFAULTS)
    ec.update(cfg.get("eventlog") or {})
    ec["targets"] = (cfg.get("eventlog") or {}).get("targets") or []
    return ec


def norm_msg(msg: str) -> str:
    """消息规范化：数字→#、压空白。同一错误模板不同参数 → 同一指纹。"""
    s = re.sub(r"\d+", "#", str(msg or ""))
    return re.sub(r"\s+", " ", s).strip()[:100]


def classify(provider: str, msg: str, hw_re: str) -> str | None:
    """hardware / chrome / None(忽略)。"""
    p = str(provider or "")
    m = str(msg or "")
    if _CHROME_RE.search(p) or _CHROME_RE.search(m):
        return "chrome"
    if re.search(hw_re, p, re.I):
        return "hardware"
    if p.strip().lower() in _APP_ERR_PROVIDERS and _CHROME_RE.search(m):
        return "chrome"
    return None


def match_ignore(provider, event_id, msg, rules) -> str | None:
    """命中忽略规则返回 reason 字符串，否则 None。

    规则字段（全部可选，但至少要有一个筛选项，否则会忽略一切）：
      provider_re —— provider 正则（忽略大小写）
      event_ids   —— 事件 ID 白名单列表（只有这些 ID 才忽略）
      message_re  —— 消息正则（忽略大小写）
      reason      —— 备注，展示在告警卡的「已抑制」行
    """
    p = str(provider or "")
    m = str(msg or "")
    try:
        eid = int(event_id)
    except (TypeError, ValueError):
        eid = None
    for r in rules or []:
        if not isinstance(r, dict):
            continue
        pre = r.get("provider_re") or r.get("provider") or ""
        mre = r.get("message_re") or ""
        ids = r.get("event_ids") or []
        if not pre and not mre and not ids:
            continue                                   # 空规则视为无效，避免误伤全部
        if pre and not re.search(str(pre), p, re.I):
            continue
        if mre and not re.search(str(mre), m, re.I):
            continue
        if ids:
            try:
                allow = {int(x) for x in ids}
            except (TypeError, ValueError):
                allow = set()
            if eid not in allow:
                continue
        return str(r.get("reason") or "已知噪音")
    return None


def fingerprint(cat: str, provider: str, event_id, norm: str) -> str:
    key = "|".join((cat, str(provider or "").lower(), str(event_id), norm))
    return hashlib.md5(key.encode("utf-8")).hexdigest()[:12]


def aggregate(events: list, window_hours: int, min_count: int, hw_re: str,
              now: dt.datetime | None = None, ignore_rules: list | None = None,
              stats: dict | None = None) -> list:
    """按指纹聚合 24h 窗口内的事件，返回达标的条目列表。

    条目 = {fp, cat, provider, event_id, count, last, sample, norm}

    `ignore_rules` 命中的事件**不进 hits**，而在 `stats`（传入的 dict）里累计：
      stats["ignored"] —— 被抑制的总条数
      stats["ignored_groups"] —— [{provider, event_id, count, reason}]（按 provider+ID 聚合）
    """
    now = now or dt.datetime.now()
    since = now - dt.timedelta(hours=window_hours)
    groups: dict[str, dict] = {}
    ig_groups: dict[str, dict] = {}
    ig_total = 0
    for e in events or []:
        try:
            t = dt.datetime.strptime(str(e.get("t")), "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        if t < since:
            continue
        cat = classify(e.get("p"), e.get("m"), hw_re)
        if not cat:
            continue
        reason = match_ignore(e.get("p"), e.get("i"), e.get("m"), ignore_rules)
        if reason:
            ig_total += 1
            k = "%s#%s" % (str(e.get("p") or ""), str(e.get("i")))
            g = ig_groups.setdefault(k, {"provider": e.get("p") or "",
                                         "event_id": e.get("i"), "count": 0,
                                         "reason": reason})
            g["count"] += 1
            continue
        norm = norm_msg(e.get("m"))
        fp = fingerprint(cat, e.get("p"), e.get("i"), norm)
        g = groups.setdefault(fp, {
            "fp": fp, "cat": cat, "provider": e.get("p") or "", "event_id": e.get("i"),
            "count": 0, "last": str(e.get("t")), "sample": (e.get("m") or "")[:160],
            "norm": norm,
        })
        g["count"] += 1
        if str(e.get("t")) > g["last"]:
            g["last"] = str(e.get("t"))
    hits = [g for g in groups.values() if g["count"] >= int(min_count)]
    hits.sort(key=lambda x: (-x["count"], x["last"]))
    if stats is not None:
        stats["ignored"] = ig_total
        stats["ignored_groups"] = sorted(ig_groups.values(),
                                         key=lambda x: -x["count"])
    return hits


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"fingerprints": {}, "last_scan": ""}


def save_state(st: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def build_alert_markdown(target: dict, hits: list, cfg: dict,
                         now: dt.datetime | None = None,
                         ignored: list | None = None) -> tuple[str, str]:
    """一条聚合告警卡。返回 (title, markdown)。

    `ignored` 是忽略规则命中的分组（[{provider, event_id, count, reason}]），
    只在卡片末尾注明「已抑制」，不单独告警。
    """
    now = now or dt.datetime.now()
    name = target.get("name") or target.get("host") or ""
    cat_cn = {"hardware": "🧱 硬件", "chrome": "🌐 Chrome"}
    lines = [f"### 🖥️ 事件日志告警：{name}（{target.get('host')}）", ""]
    for g in hits[: int(cfg.get("max_items_per_alert", 8))]:
        lines.append(
            "- **%s** `%s` 事件 #%s — **24h 内 %d 次**（最近 %s）"
            % (cat_cn.get(g["cat"], g["cat"]), g["provider"] or "?", g["event_id"],
               g["count"], g["last"][5:16]))
        if g.get("sample"):
            sample = g["sample"][:110]
            lines.append(f"  > {sample}")
    ig = [x for x in (ignored or []) if x.get("count")]
    if ig:
        desc = "；".join("`%s` #%s ×%d（%s）" % (x.get("provider") or "?", x.get("event_id"),
                                             x.get("count"), x.get("reason") or "已知噪音")
                         for x in ig[:5])
        lines.append("")
        lines.append(f"> ⚪ 已按规则抑制的已知噪音（仍可在平台「事件日志」页查到）：{desc}")
    lines.append("")
    lines.append("> 同一错误 %s 小时内超过 %d 次才告警；同一错误 %s 小时内只告警一次。"
                 % (cfg.get("window_hours"), int(cfg.get("min_count", 3)) - 1,
                    cfg.get("alert_cooldown_hours")))
    lines.append("> 扫描时间 %s" % now.strftime("%m-%d %H:%M"))
    return ("告警：%s 事件日志 %d 类错误频发" % (name, len(hits)), "\n".join(lines))


def run(cfg: dict, send: bool = True, dry: bool = False, fetcher=None,
        now: dt.datetime | None = None) -> dict:
    """主入口：逐目标扫描 → 聚合 → 冷却过滤 → 发一条聚合卡。

    返回 summary = {scanned: [{target, total, hardware, chrome, hits, error}],
                    sent: bool, hits_total: int}
    """
    ec = load_config(cfg)
    now = now or dt.datetime.now()
    state = load_state()
    now_iso = now.strftime("%Y-%m-%d %H:%M:%S")
    summary = {"scanned": [], "sent": False, "hits_total": 0}

    if not ec.get("enabled", True):
        summary["disabled"] = True
        return summary

    webhook = None
    if send and not dry:
        import monitor_alert
        al = cfg.get("alert") or {}
        webhook = monitor_alert.DingTalkWebhook(
            webhook_url=al.get("webhook_url", ""),
            secret=al.get("sign_secret", ""),
            at_mobiles=al.get("at_mobiles", []),
            at_all=bool(al.get("at_all", False)),
        )

    results = fetcher() if fetcher else read_results()

    for target in ec.get("targets") or []:
        host = target.get("host") or ""
        if not host:
            continue
        rec = next((r for r in results if str(r.get("host")) == host), {})
        events = rec.get("events") or []
        err = str(rec.get("error") or "")
        if not rec:
            err = ("采集器无输出（data/eventlog_events.json 不存在——"
                   "计划任务「展厅播控事件日志采集」未运行或失败）")
        st: dict = {}
        hits = aggregate(events, int(ec.get("window_hours", 24)),
                         int(ec.get("min_count", 3)),
                         ec.get("hardware_provider_re", ""), now,
                         ignore_rules=ec.get("ignore_rules") or [], stats=st)
        keep = [e for e in events if classify(e.get("p"), e.get("m"),
                                              ec.get("hardware_provider_re", ""))]

        cat_cnt = {"hardware": 0, "chrome": 0}
        for e in keep:
            c = classify(e.get("p"), e.get("m"), ec.get("hardware_provider_re", ""))
            if c:
                cat_cnt[c] += 1

        # 冷却过滤：同一指纹 24h 内已告警过的不再发
        cooldown = float(ec.get("alert_cooldown_hours", 24))
        fresh = []
        for g in hits:
            prev = (state.get("fingerprints") or {}).get(g["fp"]) or {}
            last_alert = prev.get("last_alert") or ""
            try:
                if last_alert and (now - dt.datetime.strptime(
                        last_alert, "%Y-%m-%d %H:%M:%S")).total_seconds() < cooldown * 3600:
                    continue
            except ValueError:
                pass
            fresh.append(g)

        summary["scanned"].append({
            "target": target.get("name") or host, "host": host, "total": len(events),
            "error": err, "hardware": cat_cnt["hardware"], "chrome": cat_cnt["chrome"],
            "hits": hits, "fresh": len(fresh),
            "ignored": st.get("ignored", 0),
            "ignored_groups": st.get("ignored_groups") or [],
        })
        summary["hits_total"] += len(hits)

        # last_scan 每次成功扫描都更新 —— 否则没有告警时 due() 恒为 True，
        # 巡检循环每 5 分钟就会白扫一遍（2026-09-23 实测发现）
        if not dry and host:
            state["last_scan"] = now_iso

        if not fresh:
            continue
        # 落冷却标记（dry 模式除外——dry 不应影响线上状态）
        if not dry:
            for g in fresh:
                state.setdefault("fingerprints", {})[g["fp"]] = {
                    "last_alert": now_iso, "host": host, "count": g["count"],
                    "provider": g["provider"], "event_id": g["event_id"],
                }
            save_state(state)
        if webhook is not None and not dry:
            title, text = build_alert_markdown(target, fresh, ec, now,
                                               ignored=st.get("ignored_groups"))
            summary["sent"] = bool(webhook.send_markdown(title, text))

    # 上报到 IT 统一运维平台（展厅 → 事件日志页）；dry 模式不上报
    if not dry:
        try:
            _push_platform(cfg)
        except Exception as exc:                              # noqa: BLE001
            log.warning("事件日志平台上报异常：%s", exc)
    return summary


def due(cfg: dict, now: dt.datetime | None = None) -> bool:
    """挂巡检循环的节流判断：距上次扫描超过 scan_interval_minutes 才扫。"""
    ec = load_config(cfg)
    if not ec.get("enabled", True) or not ec.get("targets"):
        return False
    now = now or dt.datetime.now()
    try:
        last = (load_state().get("last_scan") or "")
        if not last:
            return True
        delta = (now - dt.datetime.strptime(last, "%Y-%m-%d %H:%M:%S")).total_seconds()
        return delta >= float(ec.get("scan_interval_minutes", 30)) * 60
    except ValueError:
        return True


if __name__ == "__main__":
    import argparse
    import sys
    sys.path.insert(0, str(BASE))
    import vnc_monitor as vm

    ap = argparse.ArgumentParser(description="播控电脑事件日志监控（硬件/Chrome 错误聚合告警）")
    ap.add_argument("--once", action="store_true", help="立即扫描一轮")
    ap.add_argument("--show", action="store_true", help="只打印结果，不发送钉钉（dry）")
    args = ap.parse_args()
    cfg = vm.load_config()
    if args.show:
        r = run(cfg, send=False, dry=True)
    else:
        r = run(cfg, send=True)
    print(json.dumps({k: v for k, v in r.items() if k != "scanned"},
                     ensure_ascii=False))
    for s in r.get("scanned") or []:
        print("== %s (%s) 事件 %d 条 | 硬件 %d / Chrome %d | 达标 %d 类（未冷却 %d）| 已抑制 %d 条%s"
              % (s["target"], s["host"], s["total"], s["hardware"], s["chrome"],
                 len(s["hits"]), s["fresh"], s.get("ignored", 0),
                 ("| 错误: " + s["error"]) if s["error"] else ""))
        for g in s.get("ignored_groups") or []:
            print("   [忽略] %s #%s x%d :: %s"
                  % (g.get("provider"), g.get("event_id"), g.get("count"), g.get("reason")))
        for g in s["hits"]:
            mark = " " if g in [x for x in s["hits"]][:0] else ""
            print("   [%s] %s #%s x%d 最近 %s :: %s"
                  % (g["cat"], g["provider"], g["event_id"], g["count"],
                     g["last"], g["sample"][:80]))
