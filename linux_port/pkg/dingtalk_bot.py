#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
dingtalk_bot.py — 展厅大屏巡检问答机器人（钉钉 Stream 模式常驻服务）

做什么
------
在钉钉群里 @机器人 提问，机器人把「巡检背景资料 + 用户问题」交给
腾讯云大模型（TokenHub OpenAI 兼容接口），再把回答发回群里。

背景资料（每轮实时汇总）：
  * 各目标最新一轮巡检结果（正常 / 异常 / 变化比例）
  * 当天异常事件时间线（从 shots/ 的 record.json 聚合）
  * 巡检配置摘要（目标清单、时间窗、间隔、阈值）

内置指令（不经过大模型，直接回复）：
  帮助 / help / ?            用法说明
  状态 / status              各目标当前巡检状态
  报表 / 报表链接 / link     网页报表地址

运行
----
    python dingtalk_bot.py            前台运行
    start_bot.bat                     计划任务方式启动
依赖：dingtalk-stream（已装进隔离 venv）
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import sys
import threading
import time
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path

import requests

try:
    import dingtalk_stream
except ImportError:
    dingtalk_stream = None

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import llm_client
import monitor_detect as detect  # noqa: E402  复用 TYPE_LABEL
import report as reporting

if dingtalk_stream is None:
    print("缺少依赖 dingtalk-stream，请先安装：pip install dingtalk-stream")
    sys.exit(2)

# ---------------------------------------------------------------------------
# 配置与日志
# ---------------------------------------------------------------------------
CONFIG_PATH = BASE_DIR / "config.json"
SHOTS_DIR = BASE_DIR / "shots"
LOG_DIR = BASE_DIR / "logs"

log = logging.getLogger("vncmon.bot")


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    fh = RotatingFileHandler(LOG_DIR / "dingtalk_bot.log", maxBytes=3 * 1024 * 1024,
                             backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)


def load_cfg() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 巡检上下文（供大模型回答巡检相关问题）
# ---------------------------------------------------------------------------
CFG_CACHE_SECONDS = 120  # config 2 分钟缓存
_cfg_cache = {"ts": 0.0, "data": None}
_status_cache = {"ts": 0.0, "data": None}
_ctx_lock = threading.Lock()


def _cached_cfg() -> dict:
    with _ctx_lock:
        now = time.time()
        if _cfg_cache["data"] is None or now - _cfg_cache["ts"] > CFG_CACHE_SECONDS:
            try:
                _cfg_cache["data"] = load_cfg()
                _cfg_cache["ts"] = now
            except Exception as exc:
                log.warning("读取 config.json 失败：%s", exc)
        return _cfg_cache["data"] or {}


def _fmt_time(t: str) -> str:
    try:
        return dt.datetime.fromisoformat(t).strftime("%H:%M:%S")
    except Exception:
        return str(t or "")


def collect_latest_status() -> dict:
    """扫描 shots/ 下各目标最新一轮 record.json，返回 {目标名: record}。"""
    latest: dict[str, dict] = {}
    if not SHOTS_DIR.exists():
        return latest
    for f in SHOTS_DIR.glob("*/*/record.json"):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            key = rec.get("target", "")
            if not key:
                continue
            cur = latest.get(key)
            if cur is None or (rec.get("time", "") > cur.get("time", "")):
                latest[key] = rec
        except Exception:
            continue
    return latest


def build_monitor_context() -> str:
    """汇总巡检背景资料（每 60s 缓存一次，避免每次 @ 都全盘扫描）。"""
    with _ctx_lock:
        now = time.time()
        if _status_cache["data"] is not None and now - _status_cache["ts"] < 60:
            return _status_cache["data"]
    cfg = _cached_cfg()
    lines = []

    # 配置摘要
    sched = cfg.get("schedule", {})
    det = cfg.get("detection", {})
    lines.append("【巡检配置】")
    lines.append(f"- 时间窗：每周{'+'.join(['一','二','三','四','五','六','日'][d-1] for d in sched.get('days', []))} "
                 f"{sched.get('start')}-{sched.get('end')}，每 {sched.get('interval_minutes')} 分钟一轮")
    lines.append(f"- 监控 {len(cfg.get('targets', []))} 个目标 / "
                 f"{sum(int(t.get('screens', 1)) for t in cfg.get('targets', []))} 块屏；"
                 f"告警项：黑屏、空白页、崩溃页、登录页、内容缺失、画面变化>"
                 f"{float(det.get('change_ratio_threshold', 0.70)) * 100:.0f}%")
    ar = cfg.get("auto_refresh") or {}
    if ar.get("enabled", True):
        try:
            kinds_cn = "、".join(
                detect.TYPE_LABEL.get(k, k) for k in (ar.get("kinds") or [])
            )
        except Exception:
            kinds_cn = "白屏、崩溃"
        lines.append(
            f"- 自助恢复：出现 {kinds_cn} 时先自动向大屏发送刷新键（"
            f"{'/'.join('+'.join(k) for k in (ar.get('keys') or []))}）"
            f"最多 {int(ar.get('max_attempts', 2))} 次，刷新后仍异常才告警")
    targets_desc = "；".join(
        f"{t.get('name')}({t.get('host')},{int(t.get('screens', 1))}屏)" for t in cfg.get("targets", [])
    )
    lines.append(f"- 目标：{targets_desc}")

    # 最新状态
    latest = collect_latest_status()
    lines.append("")
    lines.append("【各目标最新巡检结果】")
    if not latest:
        lines.append("- 暂无巡检记录")
    for name, rec in latest.items():
        err = rec.get("error")
        if err:
            lines.append(f"- {name}：🔴 采集失败（{err[:80]}）时间 {rec.get('time')}")
            continue
        screens = rec.get("screens", [])
        bad = [s for s in screens if s.get("status") != "ok"]
        fixed = [s for s in screens if s.get("auto_refresh") == "recovered"]
        fixed_txt = ""
        if fixed:
            fixed_txt = "；已自动刷新恢复：" + "、".join(f"屏{s.get('index')}" for s in fixed)
        if bad:
            bad_desc = "、".join(
                f"屏{s.get('index')} {detect.TYPE_LABEL.get(s.get('status'), s.get('status'))}" for s in bad
            )
            lines.append(f"- {name}：🔴 {len(bad)} 处异常（{bad_desc}）时间 {rec.get('time')}{fixed_txt}")
        else:
            lines.append(f"- {name}：✅ 全部正常（{len(screens)} 屏）时间 {rec.get('time')}{fixed_txt}")

    # 当天异常事件时间线
    today = dt.date.today().strftime("%Y-%m-%d")
    events = []
    for f in SHOTS_DIR.glob(f"{today}/*/record.json"):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            if rec.get("error"):
                events.append(f"{_fmt_time(rec.get('time', ''))} {rec.get('target')} 采集失败")
                continue
            for s in rec.get("screens", []):
                if s.get("status") != "ok":
                    events.append(
                        f"{_fmt_time(rec.get('time', ''))} {rec.get('target')} 屏{s.get('index')} "
                        f"{detect.TYPE_LABEL.get(s.get('status'), s.get('status'))}"
                    )
        except Exception:
            continue
    lines.append("")
    lines.append(f"【今日（{today}）异常事件】")
    if events:
        lines.extend(f"- {e}" for e in events[-30:])  # 最多 30 条，防止 prompt 过长
        if len(events) > 30:
            lines.append(f"- ……另有 {len(events) - 30} 条更早事件")
    else:
        lines.append("- 无异常事件")

    text = "\n".join(lines)
    with _ctx_lock:
        _status_cache["data"] = text
        _status_cache["ts"] = time.time()
    return text


# ---------------------------------------------------------------------------
# 指令（不经过大模型）
# ---------------------------------------------------------------------------
REPORT_URL_FALLBACK = ""


def cmd_help() -> str:
    return (
        "### 🤖 展厅大屏巡检机器人\n\n"
        "在群里 **@我** 并输入问题即可，我会结合巡检数据回答：\n\n"
        "- 直接提问：`@机器人 右侧大屏现在正常吗`\n"
        "- **状态** / **status**：查看各目标当前状态\n"
        "- **刷新 目标名**：远程刷新某块屏的页面，如 `@机器人 刷新 左1中`\n"
        "- **已确认**：查看当前「人工确认无异常」的条目\n"
        "- **取消确认 目标名**：撤销确认，恢复该目标的钉钉告警\n"
        "- **报表** / **link**：获取网页报表链接\n"
        "- **帮助** / **help**：本说明\n\n"
        "> 👌 **告警消息上的「确认无异常」按钮**：现场确认画面没问题时点一下，\n"
        "> 该告警立即解除，并在静默期内不再打扰（报表仍如实记录）。\n\n"
        "> 巡检背景会实时同步，欢迎询问异常原因、处理建议等"
    )


def cmd_status() -> str:
    latest = collect_latest_status()
    if not latest:
        return "### 📊 巡检状态\n\n暂无巡检记录（巡检尚未开始或留档目录为空）。"
    lines = ["### 📊 各目标当前状态", ""]
    n_ok = n_bad = 0
    for name, rec in latest.items():
        err = rec.get("error")
        if err:
            lines.append(f"- 🔴 **{name}**：采集失败（{err[:60]}）")
            n_bad += 1
            continue
        screens = rec.get("screens", [])
        bad = [s for s in screens if s.get("status") != "ok"]
        if bad:
            bad_desc = "、".join(
                f"屏{s.get('index')} {detect.TYPE_LABEL.get(s.get('status'), s.get('status'))}" for s in bad
            )
            lines.append(f"- 🔴 **{name}**：{len(bad)} 处异常（{bad_desc}）· {_fmt_time(rec.get('time', ''))}")
            n_bad += 1
        else:
            lines.append(f"- ✅ **{name}**：全部正常 · {_fmt_time(rec.get('time', ''))}")
            n_ok += 1
    lines += ["", f"合计：{n_ok} 个正常 / {n_bad} 个异常"]
    return "\n".join(lines)


def cmd_link() -> str:
    cfg = _cached_cfg()
    try:
        import exh_monitor as vnc_monitor
        url = vnc_monitor.index_url(cfg)
    except Exception:
        rcfg = cfg.get("report", {})
        url = f"http://203.0.113.1:{rcfg.get('port', 8080)}/index.html"
    return (
        "### 🔗 网页报表\n\n"
        f"👉 [**巡检总览（含截图）**]({url})\n\n"
        f"地址：`{url}`\n\n"
        "> 手机需与企业内网连通才能打开"
    )


def cmd_acks() -> str:
    """列出当前「人工确认无异常」的条目。"""
    import monitor_ack
    rows = monitor_ack.list_acks()
    if not rows:
        return (
            "### 👌 人工确认无异常\n\n"
            "当前没有已确认的条目。\n\n"
            "收到告警后，若现场确认画面没问题，直接在**告警消息上点"
            "「✅ 确认无异常」按钮**：该告警立即解除，并在静默期内不再打扰"
            "（报表仍如实记录）。"
        )
    lines = ["### 👌 已确认无异常的条目", ""]
    for r in rows:
        until = str(r.get("until", "")).replace("T", " ")[5:16]
        lines.append(
            f"- **{r['target']}** 屏{r['screen']} {monitor_ack.short_label(r['kind'])}"
            f" —— {r.get('by', '')}，静默至 {until}")
    lines += ["", "撤销：`@机器人 取消确认 <目标名>`（会立即恢复该目标的告警）"]
    return "\n".join(lines)


def handle_unack_command(question: str) -> str:
    """处理「@机器人 取消确认 <目标>」：撤销人工确认，恢复告警。"""
    import monitor_ack
    cfg = _cached_cfg()
    hits = find_target_hits(cfg, question)
    if not hits:
        return list_targets_markdown("↩️ 取消确认", "没有从消息里识别出目标，请带上目标名：")
    removed_all = []
    for t in hits:
        name = t.get("name", t.get("host", "?"))
        for screen, kind in monitor_ack.remove_acks(name):
            removed_all.append(f"{name} 屏{screen} {monitor_ack.short_label(kind)}")
    if not removed_all:
        names = "、".join(t.get("name", "?") for t in hits)
        return (f"### ↩️ 取消确认\n\n**{names}** 当前没有已确认的条目"
                f"（可能未确认过，或静默期已过）。")
    return ("### ↩️ 已取消人工确认，恢复钉钉告警\n\n"
            + "\n".join(f"- {x}" for x in removed_all)
            + "\n\n> 若这些异常仍然存在，下一轮巡检会重新告警。")


# ---------------------------------------------------------------------------
# @机器人刷新某个页面
# ---------------------------------------------------------------------------
def _target_keywords(target: dict) -> set:
    """生成一个目标的可匹配关键词：名称/主机/slug 整体 + 名称的显著片段。

    片段切法：「屏幕13示例化工」→「屏幕13」「示例化工」。
    「中文+数字」的片段要求中文部分至少 2 个字（「屏幕13」✅、「左1」/「屏1」✂，
    避免一个字+数字的短词把同类目标全部误命中）；纯数字只保留 3 位以上。
    """
    kws = set()
    for ident in (target.get("name", ""), target.get("host", ""), target.get("slug", "")):
        if ident:
            kws.add(ident)
    name = target.get("name", "")
    for seg in re.split(r"[-—－：:（）()、\s]+", name):
        if not seg:
            continue
        for piece in re.findall(r"[\u4e00-\u9fff]+[0-9]*|[0-9]{3,}|[A-Za-z]{2,}[0-9]*", seg):
            m = re.match(r"^([\u4e00-\u9fff]+)([0-9]*)$", piece)
            if m and m.group(2):                       # 中文+数字
                if len(m.group(1)) >= 2:
                    kws.add(piece)
            elif piece.isdigit():                      # 纯数字
                if len(piece) >= 3:
                    kws.add(piece)
            elif len(piece) >= 2:                      # 中文/字母
                kws.add(piece)
    return kws


def find_target_hits(cfg: dict, text: str) -> list[dict]:
    """在消息文本里找提到的监控目标。

    命中后按「最长关键词」消歧：用户说「右侧6个屏」时只留 right6，
    不会因为都带「右侧」二字把右侧其它屏全拉进来。
    """
    text = text or ""
    hits = []  # (target, 最长命中关键词长度)
    for t in cfg.get("targets", []):
        if not t.get("enabled", True):
            continue
        best = 0
        for kw in _target_keywords(t):
            if kw in text and len(kw) > best:
                best = len(kw)
        if best:
            hits.append((t, best))
    if not hits:
        return []
    top = max(b for _, b in hits)
    return [t for t, b in hits if b == top]


def list_targets_markdown(title: str, prefix: str) -> str:
    cfg = _cached_cfg()
    names = [t.get("name", t.get("host", "?"))
             for t in cfg.get("targets", []) if t.get("enabled", True)]
    lines = [f"### {title}", "", prefix, "", "当前监控目标："]
    lines.extend(f"- {n}" for n in names)
    lines.append("\n用法示例：`@机器人 刷新 左1中`")
    return "\n".join(lines)


def do_refresh_target(target: dict, cfg: dict) -> str:
    """向目标发送刷新键并复查画面，返回给用户的 markdown。"""
    import exh_input as screen_recover
    import exh_monitor as vnc_monitor

    name = target.get("name", target.get("host", "?"))
    keys_list = list((cfg.get("auto_refresh") or {}).get("keys") or [["f5"]])
    sent, method = "", ""
    for keys in keys_list:
        try:
            ok, m = screen_recover.refresh_target(
                target, keys, cfg, finder=vnc_monitor.find_target_windows)
        except Exception as exc:
            log.warning("[刷新] %s 发键异常：%s", name, exc)
            ok, m = False, "exception"
        if ok:
            sent, method = "+".join(str(k) for k in keys), m
            break
    if not sent:
        # 窗口可能还没开：先拉起连接再试一次
        try:
            vnc_monitor.ensure_viewer(target, cfg)
            ok, m = screen_recover.refresh_target(
                target, keys_list[0], cfg, finder=vnc_monitor.find_target_windows)
            if ok:
                sent, method = "+".join(keys_list[0]), m
        except Exception as exc:
            log.warning("[刷新] %s 拉起 VNC 失败：%s", name, exc)

    if not sent:
        return (f"### ⚠️ 刷新失败\n\n"
                f"**{name}**：未能向 VNC 窗口发送刷新按键（连接可能不可用），\n\n"
                f"稍后由巡检自动重试；若持续失败会正常告警。")

    # 复查：巡检锁空闲时立刻截一张图判定；被巡检占用就交给下一轮
    try:
        if (vnc_monitor.DATA_DIR / "cycle.lock").exists():
            verify = "⏳ 巡检正在进行，暂不复查——下一轮巡检（约 5 分钟内）会自动确认"
        else:
            detect_cfg = cfg.get("detection", {})
            img = vnc_monitor.capture_once(target, cfg, attempts=1)
            screens = detect.split_screens(
                img, int(target.get("screens", 1)),
                (int(target.get("screen_width", 1920)), int(target.get("screen_height", 1080))))
            res = detect.analyze_screen(screens[0], 1, detect_cfg,
                                        run_ocr=bool(detect_cfg.get("run_ocr", True)),
                                        prev_gray=None)
            verify = ("✅ 复查通过：画面正常" if res.ok
                      else f"⚠️ 复查仍异常：{detect.TYPE_LABEL.get(res.anomaly, res.anomaly)}"
                           f"（{res.detail[:80]}）")
    except Exception as exc:
        verify = f"（复查失败：{exc}；下一轮巡检会自动确认）"

    log.info("[刷新] %s -> 已发送 %s（%s）；%s", name, sent, method, verify)
    return (
        f"### 🔄 已发送页面刷新\n\n"
        f"**目标**：{name}（{target.get('host', '')}）\n\n"
        f"**刷新按键**：{sent}（方式：{method}）\n\n"
        f"{verify}"
    )


def handle_refresh_command(question: str) -> str:
    """处理「@机器人 刷新 xxx」指令。"""
    cfg = _cached_cfg()
    hits = find_target_hits(cfg, question)
    if not hits:
        return list_targets_markdown("🔄 刷新页面", "没有从消息里识别出目标，请带上目标名：")
    if len(hits) > 1:
        names = "、".join(t.get("name", "?") for t in hits)
        sample = (hits[0].get("name") or "")[:14]
        return (f"### 🔄 刷新页面\n\n"
                f"匹配到多个目标：**{names}**\n\n请说得更具体些，例如 `@机器人 刷新 {sample}`")
    return do_refresh_target(hits[0], cfg)


# ---------------------------------------------------------------------------
# 消息处理
# ---------------------------------------------------------------------------
_CLEAN_RE = re.compile(r"@\S+\s*")


def extract_question(text: str) -> str:
    """去掉 @ 部分，取剩余文本。"""
    t = (text or "").strip()
    # 钉钉 @ 时文本里会带机器人的名字
    t = _CLEAN_RE.sub("", t, count=1)
    return t.strip()


def answer_via_llm(question: str, sender: str) -> str:
    """带着巡检背景问大模型。"""
    cfg = _cached_cfg()
    llm = llm_client.get_llm(cfg)
    if not llm.enabled:
        return (
            "⚠️ 大模型接口未配置（config.json -> llm.api_key），"
            "暂时只能处理指令：状态 / 报表 / 帮助"
        )

    ctx = build_monitor_context()
    system = (
        "你是「展厅大屏巡检机器人」，部署在展厅监控机上，通过钉钉群与运维人员对话。"
        "回答必须基于下方提供的巡检背景资料；资料里没有的信息就明说不知道，不要编造。"
        "注意：系统在检测到白屏/崩溃页面时会先自动向大屏发送刷新键尝试恢复，"
        "刷新后仍异常才会告警——背景资料里会标注「已自动刷新恢复」的屏。"
        "回答风格：简洁、分点、专业；涉及异常时给出可能原因和处理建议；"
        "适当使用 emoji；长度控制在 300 字以内，用 markdown。"
        "如果用户问的是巡检配置/状态/异常详情，背景资料里有就直接引用。"
        "如果用户只是打招呼，简短友好地回应并提示可以问什么。"
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": f"【巡检背景资料】\n{ctx}\n\n【提问人】{sender}\n\n【问题】{question}"},
    ]
    started = time.time()
    answer = llm.chat(messages)
    if answer is None:
        log.error("LLM 调用失败：%s", llm.last_error)
        return (
            f"⚠️ 大模型接口暂时不可用（{llm.last_error}）。\n\n"
            "可以先试试指令：**状态** / **报表** / **帮助**"
        )
    log.info("LLM 回答完成（%.1fs）：%s", time.time() - started, answer[:80])
    return answer


# ---------------------------------------------------------------------------
# 钉钉 Stream 接入
# ---------------------------------------------------------------------------
class MonitorBotHandler(dingtalk_stream.ChatbotHandler):  # type: ignore[name-defined]
    """处理群里 @机器人 的消息。"""

    def __init__(self):
        super().__init__()

    async def process(self, message):
        import dingtalk_stream

        incoming_message = dingtalk_stream.ChatbotMessage.from_dict(message.data)
        text = incoming_message.text.content if incoming_message.text else ""
        question = extract_question(text)
        sender = incoming_message.sender_nick or "群成员"

        log.info("收到 @提问（%s）：%s", sender, question[:100])

        # 空消息 / 纯@
        if not question:
            self.reply_markdown("用法", cmd_help(), incoming_message)
            return dingtalk_stream.AckMessage.STATUS_OK, "OK"

        # 内置指令
        q = question.lower().strip()
        if q in ("帮助", "help", "?", "？", "h"):
            self.reply_markdown("帮助", cmd_help(), incoming_message)
            return dingtalk_stream.AckMessage.STATUS_OK, "OK"
        if q in ("状态", "status", "s", "巡检状态"):
            self.reply_markdown("巡检状态", cmd_status(), incoming_message)
            return dingtalk_stream.AckMessage.STATUS_OK, "OK"
        if q in ("报表", "link", "报表链接", "网址", "url"):
            self.reply_markdown("报表链接", cmd_link(), incoming_message)
            return dingtalk_stream.AckMessage.STATUS_OK, "OK"
        if q in ("已确认", "确认列表", "确认无异常", "acks"):
            self.reply_markdown("人工确认无异常", cmd_acks(), incoming_message)
            return dingtalk_stream.AckMessage.STATUS_OK, "OK"
        if re.match(r"^(取消确认|撤销确认|解除确认|恢复告警)", question.strip()):
            self.reply_markdown("取消确认", handle_unack_command(question), incoming_message)
            return dingtalk_stream.AckMessage.STATUS_OK, "OK"

        # 刷新指令：@机器人 刷新 <目标名>（提到具体目标、或以刷新开头的句子）
        if "刷新" in question or "refresh" in q:
            explicit = bool(re.match(r"^(帮我)?刷(新|一下|个)", question.strip())) or "refresh" in q
            if explicit or find_target_hits(_cached_cfg(), question):
                # 先回应执行中提示，再执行（连接大屏 + 发刷新键 + 复查要 1~2 分钟）
                self.reply_markdown(
                    "指令执行中",
                    "🔄 收到刷新指令，正在执行：连接大屏 → 发送刷新键 → 复查画面"
                    "（约 1~2 分钟），请稍候……",
                    incoming_message)
                refresh_holder = {}

                def _run_refresh():
                    try:
                        refresh_holder["text"] = handle_refresh_command(question)
                    except Exception:
                        log.exception("刷新指令执行异常")
                        refresh_holder["text"] = "⚠️ 刷新指令执行异常，请稍后再试"

                th2 = threading.Thread(target=_run_refresh, daemon=True)
                th2.start()
                th2.join(timeout=240)  # 刷新 + 复查可能要拉起 VNC，放宽等待
                if th2.is_alive():
                    self.reply_markdown(
                        "仍在执行",
                        "⏳ 刷新仍在进行中（大屏连接较慢），完成后不再另发通知，"
                        "可稍后发「状态」查看结果。",
                        incoming_message)
                    return dingtalk_stream.AckMessage.STATUS_OK, "OK"
                self.reply_markdown("页面刷新",
                                    refresh_holder.get("text") or "⚠️ 未能完成刷新，请重试",
                                    incoming_message)
                return dingtalk_stream.AckMessage.STATUS_OK, "OK"
            # 只是提到「刷新」但没指目标（如“页面会自动刷新吗”）→ 交给大模型回答

        # 大模型问答（耗时操作放线程，不阻塞 websocket 消息循环）
        # 先回应执行中提示，再生成回答
        self.reply_markdown(
            "指令执行中",
            f"🤖 收到，正在结合巡检数据处理：「{question[:40]}」，请稍候……",
            incoming_message)
        reply_holder = {}

        def _run_llm():
            try:
                reply_holder["text"] = answer_via_llm(question, sender)
            except Exception:
                log.exception("LLM 问答流程异常")
                reply_holder["text"] = "⚠️ 处理消息时出现异常，请稍后再试或使用指令：状态 / 报表 / 帮助"

        th = threading.Thread(target=_run_llm, daemon=True)
        th.start()
        # 等 LLM 回答（上限 90s，超时先回一句占位）
        th.join(timeout=90)
        if th.is_alive():
            self.reply_markdown("仍在处理", "⏳ 问题有点复杂，仍在生成回答，请稍等 30 秒再发一次「继续」……", incoming_message)
            return dingtalk_stream.AckMessage.STATUS_OK, "OK"

        reply = reply_holder.get("text") or "⚠️ 未能生成回答，请重试"
        self.reply_markdown("巡检问答", reply, incoming_message)
        return dingtalk_stream.AckMessage.STATUS_OK, "OK"


def main() -> int:
    setup_logging()
    cfg = load_cfg()

    bcfg = cfg.get("bot", {})
    if not bcfg.get("enabled", True):
        log.info("机器人未启用（config.json -> bot.enabled=false），退出")
        return 0

    app_cfg = cfg.get("alert", {}).get("app", {})
    client_id = app_cfg.get("client_id", "")
    client_secret = app_cfg.get("client_secret", "")
    if not client_id or not client_secret:
        log.error("缺少钉钉应用凭据（config.json -> alert.app），无法启动机器人")
        return 2

    llm = llm_client.get_llm(cfg)
    if not llm.enabled:
        log.warning("大模型 API Key 未配置（config.json -> llm.api_key），问答功能将不可用")
    else:
        # 启动时自检一次
        probe = llm.chat([{"role": "user", "content": "回复「OK」两个字即可"}],
                         max_tokens=20, timeout=30, retries=1)
        log.info("大模型自检：%s", "连通 ✅" if probe else f"失败 ❌（{llm.last_error}）")

    credential = dingtalk_stream.Credential(client_id, client_secret)
    client = dingtalk_stream.DingTalkStreamClient(credential)
    client.register_callback_handler(dingtalk_stream.ChatbotMessage.TOPIC, MonitorBotHandler())
    log.info("展厅大屏巡检问答机器人启动（LLM: %s @ %s）", llm.model, llm.base_url)
    print("机器人已启动，等待 @提问 …（Ctrl+C 退出）")
    client.start_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
