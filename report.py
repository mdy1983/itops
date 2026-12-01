# -*- coding: utf-8 -*-
"""
report.py — 巡检记录网页报表

每次巡检都会在对应留档目录里落一份：
    record.json   结构化结果（首页靠它汇总）
    report.html   该次巡检的详情页（现在画面 + 截屏明细 + 画面变化一览）

首页 shots/index.html 由 rebuild_index() 扫描所有 record.json 生成，
各页面之间全部用相对路径，所以既能用 file:// 直接打开，也能通过
report_server.py 用 http:// 访问。
"""

from __future__ import annotations

import html
import json
import datetime as dt
from pathlib import Path

import monitor_detect as detect

STYLE = """
:root{--bg:#f5f6f8;--card:#fff;--line:#e3e6ea;--txt:#1f2328;--sub:#6b7280;
--ok:#1a9f5a;--warn:#c2410c;--bad:#c0392b;--purple:#a21caf;--accent:#0b74d1;}
*{box-sizing:border-box;}
body{margin:0;background:var(--bg);color:var(--txt);
font:15px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;}
.wrap{max-width:1100px;margin:0 auto;padding:18px 14px 60px;}
h1{font-size:20px;margin:0 0 4px;}
.blogo{height:22px;width:22px;border-radius:5px;vertical-align:-5px;margin-right:8px;background:rgba(4,16,38,.5)}
h2{font-size:16px;margin:26px 0 10px;padding-left:9px;border-left:4px solid var(--accent);}
.meta{color:var(--sub);font-size:13px;}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;
padding:14px 16px;margin-bottom:14px;}
.pill{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;
color:#fff;font-weight:600;vertical-align:1px;}
.pill.ok{background:var(--ok);} .pill.bad{background:var(--bad);}
.pill.warn{background:var(--warn);} .pill.info{background:#64748b;}
.pill.login{background:var(--purple);}
table{width:100%;border-collapse:collapse;font-size:14px;}
th,td{text-align:left;padding:9px 8px;border-bottom:1px solid var(--line);
vertical-align:top;}
th{color:var(--sub);font-weight:600;font-size:13px;background:#fafbfc;}
tr:last-child td{border-bottom:none;}
td.num{width:56px;color:var(--sub);}
.detail{color:var(--sub);font-size:13px;}
img.shot{width:100%;border:1px solid var(--line);border-radius:8px;display:block;}
a{color:var(--accent);text-decoration:none;} a:hover{text-decoration:underline;}
.kv{display:flex;flex-wrap:wrap;gap:8px 26px;font-size:14px;}
.kv div{min-width:180px;}
.kv b{color:var(--sub);font-weight:600;margin-right:6px;}
.empty{color:var(--sub);padding:26px 0;text-align:center;}
.thumb{width:100%;border:1px solid var(--line);border-radius:6px;cursor:zoom-in;}
.timeline{list-style:none;margin:0;padding:0;}
.timeline li{padding:10px 0;border-bottom:1px solid var(--line);
display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;}
.timeline li:last-child{border-bottom:none;}
.back{display:inline-block;margin-bottom:12px;font-size:14px;}
code{background:#eef1f4;padding:1px 6px;border-radius:4px;font-size:13px;}
@media(max-width:640px){.wrap{padding:12px 10px 40px;} th,td{padding:7px 5px;font-size:13px;}}
"""


def _e(x) -> str:
    return html.escape(str(x if x is not None else ""))


def _page(title: str, body: str) -> str:
    return (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        # 站点图标：与 IT统一运维平台同一套品牌图标（ITOPS 徽标：齿轮 + 云 + 服务器 + 心跳）
        "<link rel=\"icon\" type=\"image/svg+xml\" href=\"/static/favicon.svg\">"
        "<link rel=\"icon\" type=\"image/png\" sizes=\"192x192\" href=\"/static/favicon-192.png\">"
        "<link rel=\"icon\" type=\"image/x-icon\" href=\"/static/favicon.ico\" sizes=\"any\">"
        "<link rel=\"apple-touch-icon\" href=\"/static/apple-touch-icon.png\">"
        "<meta name=\"theme-color\" content=\"#04122e\">"
        f"<title>{_e(title)}</title><style>{STYLE}</style></head>"
        f"<body><div class=\"wrap\">{body}</div></body></html>"
    )


def status_pill(status: str) -> str:
    if status == "ok":
        return '<span class="pill ok">正常</span>'
    cls = "bad"
    if status == detect.LOGIN:
        cls = "login"
    elif status == detect.BIG_CHANGE:
        cls = "login"
    elif status in (detect.BLANK, detect.LOW_CONTENT):
        cls = "warn"
    return f'<span class="pill {cls}">{_e(detect.TYPE_LABEL.get(status, status))}</span>'


# ---------------------------------------------------------------------------
# 记录读写
# ---------------------------------------------------------------------------
def record_file(shots_dir: Path) -> Path:
    return Path(shots_dir) / "record.json"


def write_record(shots_dir: Path, record: dict) -> None:
    shots_dir = Path(shots_dir)
    shots_dir.mkdir(parents=True, exist_ok=True)
    record_file(shots_dir).write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (shots_dir / "report.html").write_text(
        render_detail(record), encoding="utf-8"
    )


def load_records(shots_root: Path, limit: int = 200) -> list[dict]:
    root = Path(shots_root)
    if not root.exists():
        return []
    items = []
    for f in root.glob("*/*/record.json"):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            rec["_dir"] = f.parent.relative_to(root).as_posix()
            items.append(rec)
        except Exception:
            continue
    items.sort(key=lambda r: (r.get("date", ""), r.get("time", ""), r.get("_dir", "")),
               reverse=True)
    return items[:limit]


# ---------------------------------------------------------------------------
# 详情页
# ---------------------------------------------------------------------------
def render_detail(rec: dict) -> str:
    name = rec.get("target", "")
    host = rec.get("host", "")
    total = int(rec.get("screen_total", 1) or 1)
    bad = [s for s in rec.get("screens", []) if s.get("status") != "ok"]
    if rec.get("error"):
        conclusion = "🔴 采集失败"
        status = "bad"
    elif bad:
        conclusion = f"🔴 发现 {len(bad)} 处异常"
        status = "bad"
    else:
        conclusion = "✅ 全部正常"
        status = "ok"

    parts = [
        '<a class="back" href="../../index.html">← 返回巡检总览</a>',
        f"<h1><img class=\"blogo\" src=\"/static/favicon-192.png\" alt=\"\">{_e(name)} · 巡检详情</h1>",
        f'<div class="meta">{_e(host)} · {_e(rec.get("time", ""))} · '
        f'共 {total} 块屏 · {_e(rec.get("screen_size", ""))}</div>',
        '<div class="card">',
        f'<div class="kv"><div><b>结论</b>{status_pill(status)} {_e(conclusion)}</div>'
        f'<div><b>异常数</b>{len(bad)}</div>'
        f'<div><b>触发方式</b>{_e(rec.get("trigger", "定时巡检"))}</div></div>',
        "</div>",
    ]

    if rec.get("error"):
        parts.append(f'<div class="card"><b>失败原因</b><div class="detail">{_e(rec["error"])}</div></div>')

    # 滑动测试（scroll_check 轮次才有）
    st = rec.get("scroll_test") or None
    if st:
        result = st.get("result", "")
        ratio = st.get("ratio")
        ratio_txt = f"画面变化 {ratio*100:.1f}%" if isinstance(ratio, (int, float)) else "—"
        if result == "passed":
            badge = '<span class="pill ok">滑动正常</span>'
        elif result == "recovered":
            badge = '<span class="pill warn">刷新后恢复</span>'
        elif result == "failed":
            badge = '<span class="pill bad">无法滑动</span>'
        else:
            badge = '<span class="pill warn">已跳过</span>'
        ev = st.get("evidence") or ""
        ev_html = (f'<a href="./{_e(ev)}" target="_blank">'
                   f'<img class="thumb" src="./{_e(ev)}" style="max-width:320px" alt="滑动测试证据"></a>'
                   if ev else "")
        parts.append(
            "<h2>滑动测试</h2>"
            '<div class="card">'
            f'<div class="kv"><div><b>结果</b>{badge}</div>'
            f'<div><b>计划时间点</b>{_e(st.get("scheduled", ""))}</div>'
            f'<div><b>滚轮响应</b>{_e(ratio_txt)}</div></div>'
            f'<div class="detail">{_e(st.get("detail", ""))}</div>'
            f'{ev_html}'
            "</div>"
        )

    # 现在画面（全屏原图）
    parts.append("<h2>现在画面</h2>")
    if rec.get("full_img"):
        parts.append(
            f'<div class="card"><a href="./{_e(rec["full_img"])}" target="_blank">'
            f'<img class="shot" src="./{_e(rec["full_img"])}" alt="现在画面"></a>'
            '<div class="detail" style="margin-top:8px">'
            '「右侧6个屏」的现在画面是 11520×1080 的整墙拼接图，点开可放大查看</div></div>'
        )
    else:
        parts.append('<div class="card"><div class="detail">本次没有截图</div></div>')

    # 截屏明细
    parts.append("<h2>截屏明细</h2>")
    rows = []
    for s in rec.get("screens", []):
        img = s.get("image")
        prev_img = s.get("prev_image")
        cur_img = s.get("cur_image")
        if prev_img and cur_img:
            # 画面变化异常：上一轮、本轮两张独立截图并排展示。
            # 明确标注「目标 + 屏号 + 时间」：两帧内容可能差很大（页面/信号源切换），
            # 不标注容易被误看成两块不同屏幕的截图。
            slug = _e(rec.get("slug") or "")
            sidx = _e(str(s.get("index") or ""))
            ptxt = _e((s.get("prev_time") or "")[:19].replace("T", " "))
            ctxt = _e((rec.get("time") or "")[:19])
            img_html = (
                f'<a href="./{_e(prev_img)}" target="_blank">'
                f'<img class="thumb" src="./{_e(prev_img)}" style="max-width:260px" '
                f'alt="{slug} 屏{sidx} 上一轮"></a>'
                f'<div class="detail" style="text-align:center">'
                f'上一轮 · {slug} 屏{sidx}{(" · " + ptxt) if ptxt else ""}</div>'
                f'<a href="./{_e(cur_img)}" target="_blank">'
                f'<img class="thumb" src="./{_e(cur_img)}" style="max-width:260px" '
                f'alt="{slug} 屏{sidx} 本轮"></a>'
                f'<div class="detail" style="text-align:center">'
                f'本轮 · {slug} 屏{sidx}{(" · " + ctxt) if ctxt else ""}</div>'
                '<div class="detail" style="text-align:center;margin-top:6px">'
                '两帧均为同一块屏；画面内容不同表示页面/信号源切换</div>'
            )
        else:
            img_html = (
                f'<a href="./{_e(img)}" target="_blank"><img class="thumb" '
                f'src="./{_e(img)}" style="max-width:260px" alt="屏{s.get("index")}"></a>'
                if img else '<span class="detail">—</span>'
            )
        m = s.get("metrics") or {}
        mtxt = (f"亮度 {m.get('mean')} / 方差 {m.get('std')} / "
                f"边缘 {m.get('edge_density')} / 颜色 {m.get('unique_colors')}")
        stale = int(s.get("stale", 1) or 1)
        stale_html = ""
        if stale >= 3:
            stale_html = (f'<div class="detail" style="color:#c2410c">'
                          f'⚠️ 画面已连续 {stale} 轮无任何变化，'
                          f'可能该屏内容本身静止，或 VNC 未在刷新</div>')
        ack_html = ""
        if s.get("acked"):
            ack_html = ('<div class="detail" style="color:#15803d">'
                        '👌 已人工确认「无异常」（静默期内不再钉钉告警，此处仍如实记录）</div>')
        # 注意：不要写成 f'{("<div class=\"...\">" + x)}' ——
        # f-string 表达式里出现反斜杠在 Python 3.9~3.11 是语法错误（3.12 才放开）
        ocr_html = ""
        if s.get("ocr"):
            ocr_html = '<div class="detail">OCR： %s</div>' % _e(s.get("ocr", "")[:160])
        rows.append(
            f'<tr><td class="num">屏 {s.get("index")}</td>'
            f'<td>{status_pill(s.get("status", "ok"))}</td>'
            f'<td>{_e(s.get("detail", ""))}<div class="detail">{_e(mtxt)}</div>'
            f'{stale_html}{ack_html}'
            f'{ocr_html}</td>'
            f"<td>{img_html}</td></tr>"
        )
    parts.append(
        '<div class="card"><table><thead><tr><th>屏号</th><th>状态</th>'
        '<th>判定依据</th><th>截图</th></tr></thead><tbody>'
        + "".join(rows) + "</tbody></table></div>"
    )

    # 画面变化（状态一览图，收在页面尾部）
    report_img = rec.get("report_img")
    if report_img:
        parts.append("<h2>画面变化</h2>")
        parts.append(
            f'<div class="card"><a href="./{_e(report_img)}" target="_blank">'
            f'<img class="shot" src="./{_e(report_img)}" alt="状态一览"></a>'
            '<div class="detail" style="margin-top:8px">点击图片可查看原图</div></div>'
        )

    return _page(f"{name} 巡检详情 {rec.get('time','')}", "".join(parts))


# ---------------------------------------------------------------------------
# 首页
# ---------------------------------------------------------------------------
def rebuild_index(shots_root: Path, cfg: dict | None = None, limit: int = 120) -> Path:
    root = Path(shots_root)
    root.mkdir(parents=True, exist_ok=True)
    records = load_records(root, limit=limit)
    cfg = cfg or {}
    targets = cfg.get("targets", [])

    # 每个目标最近一次
    latest: dict[str, dict] = {}
    for rec in records:
        latest.setdefault(rec.get("target", ""), rec)

    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sched = cfg.get("schedule", {})
    parts = [
        "<h1><img class=\"blogo\" src=\"/static/favicon-192.png\" alt=\"\">展厅大屏巡检总览</h1>",
        f'<div class="meta">生成时间 {_e(now)} · 监控/自动恢复 '
        f'{_e(sched.get("start", "08:30"))}–{_e(sched.get("end", "20:00"))} · '
        f'告警 {_e(sched.get("alert_start", "09:30"))}–{_e(sched.get("end", "20:00"))} · '
        f'每 {_e(sched.get("interval_minutes", 5))} 分钟一轮 · '
        f'工作日（周一至周五，法定节假日不监控）</div>',
        "<h2>各目标当前状态</h2>",
    ]

    rows = []
    for t in targets:
        rec = latest.get(t.get("name", ""))
        if rec is None:
            state_html = '<span class="pill info">暂无记录</span>'
            when = "—"
            link = "—"
        else:
            bad = [s for s in rec.get("screens", []) if s.get("status") != "ok"]
            if rec.get("error"):
                state_html = '<span class="pill bad">采集失败</span>'
            elif bad:
                kinds = "、".join(sorted({detect.TYPE_LABEL.get(s.get("status"), s.get("status"))
                                          for s in bad}))
                state_html = f'<span class="pill bad">{_e(kinds)}（{len(bad)} 屏）</span>'
            else:
                state_html = '<span class="pill ok">正常</span>'
            when = _e(rec.get("time", ""))
            link = f'<a href="{_e(rec["_dir"])}/report.html">查看</a>'
        rows.append(
            f'<tr><td>{_e(t.get("name"))}</td><td class="detail">{_e(t.get("host"))}</td>'
            f'<td>{t.get("screens", 1)}</td><td>{state_html}</td>'
            f'<td class="detail">{when}</td><td>{link}</td></tr>'
        )
    parts.append(
        '<div class="card"><table><thead><tr><th>目标</th><th>地址</th><th>屏数</th>'
        '<th>当前状态</th><th>最近巡检</th><th>详情</th></tr></thead><tbody>'
        + "".join(rows) + "</tbody></table></div>"
    )

    # 今日异常时间线（与钉钉告警同源：都来自巡检记录，保证两边一致）
    # 注意：不能复用上面的 records（limit=120 只含最近几轮），要单独扫当天目录
    today = dt.datetime.now().strftime("%Y-%m-%d")
    today_dir = root / today
    today_recs = []
    if today_dir.exists():
        for f in today_dir.glob("*/record.json"):
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
                rec["_dir"] = f.parent.relative_to(root).as_posix()
                today_recs.append(rec)
            except Exception:
                continue
        today_recs.sort(key=lambda r: r.get("time", ""))
    parts.append('<h2>今日异常（与钉钉推送同源）</h2>')
    parts.append('<div class="meta">异常在网页与钉钉同时告警；钉钉点「确认无异常」后，'
                 '此处即时同步显示处理结果，无需等下一轮巡检。</div>')
    # 人工确认结果：实时读 acks.json（报表服务写、巡检只读）。
    # 不能只看 record.json 里的 acked 快照 —— 那要等下一轮巡检才会更新。
    try:
        import monitor_ack as _ack
        _acks_snapshot = _ack.load_acks()
        _ack_now = dt.datetime.now()
    except Exception:
        _ack = None
        _acks_snapshot = {}
    evs = []
    per_target = {}
    for r in today_recs:
        per_target.setdefault(r.get("target", ""), []).append(r)
    dir_map = {}
    for tname, recs in per_target.items():
        open_evs = {}
        for r in recs:
            tm = str(r.get("time", ""))[11:16]
            dir_map[tname] = r.get("_dir", "")
            bad = {}
            for s in (r.get("screens") or []):
                if s.get("status") and s.get("status") != "ok":
                    try:
                        scr = int(s.get("screen") or 1)
                    except Exception:
                        scr = 1
                    bad[scr] = s.get("status")
            for scr in list(open_evs):
                if scr not in bad and open_evs[scr]["resolved"] is None:
                    open_evs[scr]["resolved"] = tm      # 该屏本轮恢复
            for scr, kind in bad.items():
                if scr in open_evs:
                    open_evs[scr]["last"] = tm
                else:
                    open_evs[scr] = {"kind": kind, "first": tm, "last": tm, "resolved": None}
        for scr, ev in open_evs.items():
            ev.update({"target": tname, "screen": scr})
            evs.append(ev)
    evs.sort(key=lambda e: e["first"])
    if not today_recs:
        parts.append('<div class="card"><div class="empty">今天还没有巡检记录</div></div>')
    elif not evs:
        parts.append('<div class="card"><div class="empty">今天暂无异常 🎉（各目标画面均正常）</div></div>')
    else:
        rows2 = []
        for ev in evs:
            label = detect.TYPE_LABEL.get(ev["kind"], ev["kind"])
            confirmed = False
            if _ack is not None:
                try:
                    confirmed = _ack.is_acked(ev["target"], ev["screen"], ev["kind"],
                                             _ack_now, _acks_snapshot)
                except Exception:
                    confirmed = False
            if ev["resolved"] is not None:
                # 已恢复 + 曾被人工确认：两种处理结果都要展示，不能互相覆盖
                st = (f'<span class="pill ok">✅ 已恢复 {ev["resolved"]}</span>'
                      + (' <span class="pill ok">👌 已人工确认</span>' if confirmed else ''))
            elif confirmed:
                st = '<span class="pill ok">👌 已人工确认（网页与钉钉已同步）</span>'
            else:
                st = '<span class="pill bad">🟡 告警中</span>'
            link = (f'<a href="{_e(dir_map.get(ev["target"], ""))}/report.html">详情</a>'
                    if dir_map.get(ev["target"]) else '—')
            rows2.append(
                f'<tr><td>{_e(ev["first"])}</td><td>{_e(ev["target"])}</td>'
                f'<td>第 {ev["screen"]} 屏</td><td>{_e(label)}</td>'
                f'<td class="detail">{_e(ev["last"])}</td><td>{st}</td><td>{link}</td></tr>')
        parts.append(
            '<div class="card"><table><thead><tr><th>首次发现</th><th>目标</th><th>屏</th>'
            '<th>类型</th><th>最后出现</th><th>当前状态</th><th>详情</th></tr></thead><tbody>'
            + "".join(rows2) + '</tbody></table></div>')

    # 历史记录
    parts.append("<h2>最近巡检记录</h2>")
    if not records:
        parts.append('<div class="card"><div class="empty">还没有巡检记录</div></div>')
    else:
        items = []
        for rec in records:
            bad = [s for s in rec.get("screens", []) if s.get("status") != "ok"]
            if rec.get("error"):
                pill = '<span class="pill bad">采集失败</span>'
            elif bad:
                kinds = "、".join(sorted({detect.TYPE_LABEL.get(s.get("status"), s.get("status"))
                                          for s in bad}))
                pill = f'<span class="pill bad">{_e(kinds)} × {len(bad)}</span>'
            else:
                pill = '<span class="pill ok">正常</span>'
            items.append(
                f'<li>{pill}<b>{_e(rec.get("target"))}</b>'
                f'<span class="detail">{_e(rec.get("time"))}</span>'
                f'<span class="detail">{_e(rec.get("trigger", ""))}</span>'
                f'<a href="{_e(rec["_dir"])}/report.html">详情 →</a></li>'
            )
        parts.append('<div class="card"><ul class="timeline">' + "".join(items) + "</ul></div>")

    out = root / "index.html"
    # /confirm 即时重建与巡检每轮重建可能并发：先写临时文件再原子替换，
    # 避免两个进程同时写同一个文件导致首页被截断 / 内容串在一起。
    tmp = root / "index.html.tmp"
    tmp.write_text(_page("展厅大屏巡检总览", "".join(parts)), encoding="utf-8")
    tmp.replace(out)
    return out
