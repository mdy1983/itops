#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""H3C 网络 AI 运维中台
功能：
  1. 轮询 Prometheus 告警 -> 调腾讯云大模型做根因分析 -> 推送钉钉群机器人
  2. 自愈引擎：低风险动作自动执行，高风险动作推送钉钉等待确认
  3. 钉钉互动机器人（Stream 模式）：AI 问答 / 指挥修复 / 调整阈值
  4. 每日巡检报告（HTML）+ 钉钉推送链接
"""
import os
import re
import json
import time
import base64
import hmac
import hashlib
import threading
import traceback
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from h3c_cli import run_cmds

BASE = "/opt/h3c-monitor"
CONF_FILE = os.path.join(BASE, "conf", "aio_config.json")
LOG_FILE = os.path.join(BASE, "logs", "aio.log")
HEAL_LOG = os.path.join(BASE, "logs", "heal.jsonl")

DEFAULT_CONF = {
    "prometheus_url": "http://203.0.113.1:9090",
    "devices_file": os.path.join(BASE, "conf", "devices.json"),
    "rules_file": "/etc/prometheus/rules/h3c_rules.yml",
    "dingtalk_webhook": "",
    "dingtalk_sign_secret": "",
    "dingtalk_client_id": "",
    "dingtalk_client_secret": "",
    "llm_base": "https://tokenhub.tencentmaas.com/v1",
    "llm_key": "",
    "llm_model": "deepseek-v4-pro",
    "alert_poll_seconds": 30,
    "daily_report_time": "08:00",
    "report_dir": "/var/www/h3c-report",
    "report_url": "http://192.0.2.200:8088",
    "at_mobiles": [],
    "self_heal_enabled": True,
    "low_risk_auto": True,
    "notify_severities": ["critical"],
    "heal_notify": False,
    "http_port": 8000,
    # 同一告警（alertname|ip）未恢复时的推送间隔（小时）；24 = 一天一次
    "alert_notify_interval_hours": 24,
    # 告警消失多久才算「真恢复」（分钟）—— 给抖动留宽限，避免闪断后重复推送
    "alert_recover_grace_minutes": 30,
}

_lock = threading.Lock()


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_conf():
    if not os.path.exists(CONF_FILE):
        save_conf(DEFAULT_CONF)
        return dict(DEFAULT_CONF)
    with open(CONF_FILE, encoding="utf-8") as f:
        c = json.load(f)
    d = dict(DEFAULT_CONF)
    d.update(c)
    return d


def save_conf(c):
    os.makedirs(os.path.dirname(CONF_FILE), exist_ok=True)
    with open(CONF_FILE, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=2)


def load_devices(conf):
    with open(conf["devices_file"], encoding="utf-8") as f:
        return json.load(f)["devices"]


def dev_by_ip(devices, ip):
    for d in devices:
        if d["ip"] == ip:
            return d
    return None


# ----------------------------------------------------------------------------
# 大模型
# ----------------------------------------------------------------------------
SYS_PROMPT = (
    "你是资深网络运维专家（SRE），精通 H3C Comware 交换机/路由器/防火墙排障。"
    "请基于给定的监控数据，用简体中文给出简洁、专业、可执行的结论。"
    "输出格式固定为四段，不要额外寒暄：\n"
    "【故障判定】一句话说清现象与最可能根因\n"
    "【影响范围】受影响的设备/端口/业务\n"
    "【处置建议】按优先级列出 2-4 条具体操作（含 H3C 命令）\n"
    "【风险提示】执行建议的风险与注意事项"
)


def llm_chat(conf, user_prompt, max_tokens=1500, temperature=0.3):
    url = conf["llm_base"].rstrip("/") + "/chat/completions"
    payload = {
        "model": conf["llm_model"],
        "messages": [
            {"role": "system", "content": SYS_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    headers = {"Authorization": "Bearer " + conf["llm_key"],
               "Content-Type": "application/json"}
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=90)
        j = r.json()
        if "choices" in j:
            msg = j["choices"][0]["message"]
            return (msg.get("content") or "").strip() or "(模型未返回正文)"
        return f"模型调用异常: {json.dumps(j, ensure_ascii=False)[:300]}"
    except Exception as e:
        return f"模型调用失败: {e}"


# ----------------------------------------------------------------------------
# 钉钉
# ----------------------------------------------------------------------------
def dd_sign(secret):
    ts = str(round(time.time() * 1000))
    s = f"{ts}\n{secret}"
    h = hmac.new(secret.encode(), s.encode(), hashlib.sha256).digest()
    return ts, urllib.parse.quote_plus(base64.b64encode(h))


def dd_send(conf, title, text, at_mobiles=None):
    # 告警静音（按日期自动过期）：/opt/h3c-monitor/data/alert_mute.json
    #   {"dates": ["2026-09-26"], "reason": "..."}
    # 命中当天 -> 跳过钉钉推送（Prometheus 轮询 / 自愈 / 平台入库照常）；
    # 文件缺失或损坏视为不静音（fail-open，绝不因配置问题吞掉真告警）。
    try:
        _mf = os.path.join(BASE, "data", "alert_mute.json")
        with open(_mf, encoding="utf-8") as _f:
            _m = json.load(_f)
        _ds = _m.get("dates") or []
        if isinstance(_ds, str):
            _ds = [_ds]
        if any(str(_d).strip() == time.strftime("%Y-%m-%d") for _d in _ds):
            log("告警静音中（%s），本条未推送：%s" % (_m.get("reason") or "手工静音", title))
            return False
    except Exception:
        pass
    url = conf.get("dingtalk_webhook")
    if not url:
        log("钉钉 webhook 未配置，跳过推送")
        return False
    if conf.get("dingtalk_sign_secret"):
        ts, sign = dd_sign(conf["dingtalk_sign_secret"])
        url = f"{url}&timestamp={ts}&sign={sign}"
    payload = {
        "msgtype": "markdown",
        "markdown": {"title": title, "text": text},
        "at": {"atMobiles": at_mobiles or conf.get("at_mobiles") or [], "isAtAll": False},
    }
    try:
        r = requests.post(url, json=payload, timeout=15)
        j = r.json()
        if j.get("errcode") == 0:
            return True
        log(f"钉钉推送失败: {j}")
        return False
    except Exception as e:
        log(f"钉钉推送异常: {e}")
        return False


# ----------------------------------------------------------------------------
# Prometheus 查询
# ----------------------------------------------------------------------------
def prom_get(conf, path, params=None):
    try:
        r = requests.get(conf["prometheus_url"].rstrip("/") + path,
                         params=params, timeout=15)
        return r.json()
    except Exception as e:
        log(f"Prometheus 查询失败 {path}: {e}")
        return {}


def prom_query(conf, expr):
    j = prom_get(conf, "/api/v1/query", {"query": expr})
    try:
        return j["data"]["result"]
    except Exception:
        return []


def prom_alerts(conf):
    j = prom_get(conf, "/api/v1/alerts")
    try:
        return j["data"]["alerts"]
    except Exception:
        return []


# ----------------------------------------------------------------------------
# 自愈引擎
# ----------------------------------------------------------------------------
def _cfg_enter(dev, cmds, save=False):
    full = ["screen-length disable", "system-view"] + cmds + ["return"]
    if save:
        full.append("save force")
    return run_cmds(dev["ip"], dev["user"], dev["pwd"], full, wait=1.3)


# 低风险动作（自动执行）
def act_interface_undo_shutdown(dev, ifname):
    return _cfg_enter(dev, [f"interface {ifname}", "undo shutdown", "quit"])


def act_interface_shutdown(dev, ifname):
    return _cfg_enter(dev, [f"interface {ifname}", "shutdown", "quit"])


def act_poe_reset(dev, ifname):
    return _cfg_enter(dev, [f"interface {ifname}", "undo poe enable", "poe enable", "quit"])


def act_clear_mac(dev, ifname=None):
    cmd = "reset mac-address" if not ifname else f"reset mac-address interface {ifname}"
    return run_cmds(dev["ip"], dev["user"], dev["pwd"], ["screen-length disable", cmd], wait=1.5)


def act_save(dev):
    return run_cmds(dev["ip"], dev["user"], dev["pwd"], ["screen-length disable", "save force"], wait=2.0)


LOW_RISK_ACTIONS = {
    "H3CInterfaceDown": {"action": "undo_shutdown", "param": "ifname",
                         "desc": "对管理up但物理down的端口执行 undo shutdown"},
    "H3CInterfaceFlapping": {"action": "clear_mac", "param": None,
                             "desc": "清空动态MAC表，缓解震荡环路影响"},
}

HIGH_RISK_HINTS = {
    "act_interface_bounce": "重启端口（shutdown/undo shutdown）会中断该端口业务",
    "act_save": "保存配置会将当前运行配置写入启动配置",
    "act_reboot": "重启设备会导致该设备全网短暂中断",
}


def record_heal(ip, action, ifname, ok, detail=""):
    """记录自愈动作，供日报统计"""
    try:
        with open(HEAL_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": datetime.now().isoformat(timespec="seconds"),
                "ip": ip, "action": action, "ifname": ifname or "",
                "ok": bool(ok), "detail": (detail or "").strip()[:300],
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass


def load_recent_heals(hours=24):
    if not os.path.exists(HEAL_LOG):
        return []
    since = time.time() - hours * 3600
    out = []
    try:
        with open(HEAL_LOG, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                try:
                    ts = datetime.fromisoformat(r.get("ts", "")).timestamp()
                except Exception:
                    ts = 0
                if ts >= since:
                    out.append(r)
    except Exception:
        pass
    return out


def perform_action(conf, devices, ip, action, ifname=None):
    dev = dev_by_ip(devices, ip)
    if not dev:
        return False, f"未找到设备 {ip}"
    try:
        if action == "undo_shutdown":
            out = act_interface_undo_shutdown(dev, ifname)
        elif action == "shutdown":
            out = act_interface_shutdown(dev, ifname)
        elif action == "poe_reset":
            out = act_poe_reset(dev, ifname)
        elif action == "clear_mac":
            out = act_clear_mac(dev, ifname)
        elif action == "save":
            out = act_save(dev)
        else:
            return False, f"不支持的动作 {action}"
        ok = ("Error" not in out) and ("% " not in out)
        log(f"自愈执行 {ip} {action} {ifname or ''} ok={ok}")
        log(out[-800:])
        record_heal(ip, action, ifname, ok, out[-300:])
        return ok, out[-800:]
    except Exception as e:
        log(f"自愈执行失败 {ip} {action}: {e}")
        record_heal(ip, action, ifname, False, str(e))
        return False, str(e)


# ----------------------------------------------------------------------------
# 告警处理
# ----------------------------------------------------------------------------
NOTIFIED = {}
PENDING = {}


def build_alert_context(conf, alert):
    labels = alert.get("labels", {})
    ip = labels.get("ip", "")
    name = labels.get("alertname", "")
    ctx = []
    ctx.append(f"告警名称: {name}")
    ctx.append(f"告警级别: {labels.get('severity','')}")
    ctx.append(f"设备: {ip} {labels.get('role','')} {labels.get('model','')} 位置:{labels.get('location','')}")
    if labels.get("ifname"):
        ctx.append(f"端口: {labels['ifname']}")
    ctx.append(f"告警描述: {alert.get('annotations',{}).get('description','')}")
    ctx.append(f"当前值: {alert.get('annotations',{}).get('value','')}")
    ctx.append(f"开始时间: {alert.get('activeAt','')}")

    try:
        rows = prom_query(conf, f'h3c_device_up{{ip="{ip}"}}')
        if rows:
            ctx.append(f"设备SNMP可达: {rows[0]['value'][1]}")
        cpu = prom_query(conf, f'max(h3c_cpu_usage_percent{{ip="{ip}"}})')
        if cpu:
            ctx.append(f"CPU使用率: {cpu[0]['value'][1]}%")
        mem = prom_query(conf, f'max(h3c_mem_usage_percent{{ip="{ip}"}})')
        if mem:
            ctx.append(f"内存使用率: {mem[0]['value'][1]}%")
        if labels.get("ifname"):
            op = prom_query(conf, f'h3c_if_oper_status{{ip="{ip}",ifname="{labels["ifname"]}"}}')
            ad = prom_query(conf, f'h3c_if_admin_status{{ip="{ip}",ifname="{labels["ifname"]}"}}')
            if op:
                ctx.append(f"端口oper状态: {op[0]['value'][1]}")
            if ad:
                ctx.append(f"端口admin状态: {ad[0]['value'][1]}")
            err = prom_query(conf, f'rate(h3c_if_in_errors_total{{ip="{ip}",ifname="{labels["ifname"]}"}}[5m])')
            if err:
                ctx.append(f"端口错误包速率: {err[0]['value'][1]}/s")
    except Exception as e:
        ctx.append(f"(补充指标查询失败: {e})")

    downs = prom_query(conf, f'count(h3c_if_oper_status{{ip="{ip}"}} == 1)')
    if downs:
        ctx.append(f"该设备UP端口数: {downs[0]['value'][1]}")
    return "\n".join(ctx)


MAX_PER_CYCLE = 5
MAX_PER_HOUR = 30
SENT_HISTORY = []

# ---- 设备离线告警：推送前确认（防 SNMP 瞬时抖动误报）----
# Prometheus 规则只有 `h3c_device_up == 0 for 2m`：一次 snmpbulkwalk 超时
# 持续 2 分钟就会 firing，而 poll_alerts 原本发现新告警就立即推钉钉。
# 设备其实早已恢复时，用户会收到「网页显示正常、ping 也通」的假告警。
# 两道闸：① 连续 N 个轮询周期仍 firing；② 推送前复核指标即时值，已恢复就不推。
CONFIRM_ALERTS = {"H3CDeviceDown"}
CONFIRM_ROUNDS_DEFAULT = 2
# 去重状态文件的读-改-写锁（_group_worker 是多线程，原来会互相覆盖记录）
_notify_state_lock = threading.Lock()


def _recheck_device_up(conf, ip):
    """推送前复核设备当前是否仍不可达。

    返回 True  = 仍不可达（或复核失败 → fail-open，绝不吞掉真告警）
    返回 False = 当前 h3c_device_up >= 1，设备已恢复，不该再推离线告警
    """
    try:
        for r in prom_query(conf, 'h3c_device_up{ip="%s"}' % ip):
            try:
                if float(r["value"][1]) >= 1:
                    return False
            except (KeyError, ValueError, TypeError, IndexError):
                continue
    except Exception as e:
        log(f"推送前复核失败（按仍不可达处理）{ip}: {e}")
    return True

# 同一告警按天去重的落盘状态（键 = alertname|ip）
NOTIFY_STATE = os.path.join(BASE, "data", "alert_notify_state.json")


def _notify_state_load():
    try:
        with open(NOTIFY_STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _notify_state_save(st):
    try:
        tmp = NOTIFY_STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh, ensure_ascii=False)
        os.replace(tmp, NOTIFY_STATE)
    except Exception as e:
        log("告警去重状态保存失败: %s" % e)


def _notify_due(key, conf):
    """该告警现在该不该推 → (是否该推, 上次记录)。"""
    hours = float(conf.get("alert_notify_interval_hours", 24))
    rec = (_notify_state_load().get(key) or {})
    last = float(rec.get("last", 0))
    if last and time.time() - last < hours * 3600:
        return False, rec
    return True, rec


def _notify_mark(key):
    """记一次推送（first 保留首次告警时间，用于展示「已持续多久」）。"""
    # 多个 _group_worker 会并发调用：读-改-写必须加锁，否则后写的线程
    # 会用旧快照覆盖掉别的告警记录（本次 4 条告警只剩 1 条就是这么丢的）。
    with _notify_state_lock:
        st = _notify_state_load()
        rec = st.get(key) or {}
        now = time.time()
        rec["first"] = rec.get("first", now)
        rec["last"] = now
        rec["count"] = int(rec.get("count", 0)) + 1
        st[key] = rec
        _notify_state_save(st)
        return rec


def _notify_clear_gone(active_keys, conf=None):
    """告警不再 firing → 记 gone_since；超过宽限期才真正清除（抖动不清除）。"""
    with _notify_state_lock:
        conf = conf or {}
        grace = float(conf.get("alert_recover_grace_minutes", 30)) * 60.0
        st = _notify_state_load()
        now = time.time()
        changed = False
        for k, rec in list(st.items()):
            if k in active_keys:
                if rec.get("gone_since"):
                    rec.pop("gone_since", None)
                    changed = True
                continue
            if not rec.get("gone_since"):
                rec["gone_since"] = now
                changed = True
            elif now - float(rec["gone_since"]) > grace:
                st.pop(k, None)
                changed = True
        if changed:
            _notify_state_save(st)
        return [k for k in st if k not in active_keys]


def _fp(a):
    return a.get("fingerprint", "") + "|" + str(a.get("activeAt", ""))


def _rate_ok():
    now = time.time()
    while SENT_HISTORY and now - SENT_HISTORY[0] > 3600:
        SENT_HISTORY.pop(0)
    return len(SENT_HISTORY) < MAX_PER_HOUR


def handle_group(conf, devices, name, ip, items, rec=None):
    """告警聚合处理：低风险自愈 + 按级别决定是否推送。
    注意：告警推送不做 AI 分析，AI 分析仅在钉钉 @机器人 时按需触发。"""
    labels = items[0].get("labels", {})
    sev = labels.get("severity", "warning")
    ifname = labels.get("ifname", "")

    # 1) 自愈（与通知解耦，低风险动作自动执行）
    heal_note = ""
    rule = LOW_RISK_ACTIONS.get(name)
    if rule and conf.get("self_heal_enabled") and conf.get("low_risk_auto") and len(items) <= 3:
        if rule["param"] == "ifname":
            if ifname:
                ok, out = perform_action(conf, devices, ip, rule["action"], ifname)
                heal_note = (f"\n> ⚙️ 自愈已自动执行：`{rule['action']} {ifname}`\n" if ok
                             else f"\n> ⚠️ 自愈执行失败：{out}\n")
        else:
            ok, out = perform_action(conf, devices, ip, rule["action"])
            heal_note = (f"\n> ⚙️ 自愈已自动执行：`{rule['action']}`\n" if ok
                         else f"\n> ⚠️ 自愈执行失败：{out}\n")

    # 2) 通知策略：仅推送 notify_severities 中的级别（默认 critical）。
    #    warning 级别不推送，仅计入每日网页巡检报告统计。
    if sev not in conf.get("notify_severities", ["critical"]):
        log(f"不推送（{sev} 仅计入日报）: {name} {ip} x{len(items)}")
        return False

    ports = sorted({a.get("labels", {}).get("ifname", "") for a in items
                    if a.get("labels", {}).get("ifname")})
    emoji = "🔴" if sev == "critical" else "🟠"
    title = f"{emoji} {name} - {ip}"
    md = (f"### {emoji} 监控告警：{name}\n\n"
          f"- **对象**：`{ip}` {labels.get('role','')} {labels.get('model','')}\n"
          f"- **位置**：{labels.get('location','')}\n"
          f"- **级别**：{sev}\n")
    if len(items) == 1:
        md += f"- **说明**：{items[0].get('annotations',{}).get('description','')}\n"
    else:
        md += (f"- **数量**：{len(items)} 条同类告警\n"
               f"- **涉及端口**：{', '.join(ports[:20])}\n")
    md += heal_note
    if len(items) > 1:
        md += f"\n> 💡 本次已合并 {len(items)} 条同类告警，避免刷屏。\n"
    if rec and int(rec.get("count", 0)) > 0:
        # 之前推过 → 这是「还没恢复」的每日提醒，说清持续了多久
        days = (time.time() - float(rec.get("first", time.time()))) / 86400.0
        md += (f"- **持续**：首次 {time.strftime('%m-%d %H:%M', time.localtime(float(rec['first'])))}"
               f"，仍未恢复，已持续 {days:.1f} 天（第 {int(rec['count']) + 1} 次提醒）\n")
    md += "\n> 需要深度分析请在群里 @机器人，例如：`分析 " + ip + "`"

    dd_send(conf, title, md)
    log(f"已推送告警 {name} {ip} x{len(items)}")
    return True


def _group_worker(conf, devices, name, ip, items, key, rec=None):
    """推送线程包装：只有真的发出去了才记一次去重（发失败不占用当天名额）。"""
    try:
        ok = handle_group(conf, devices, name, ip, items, rec=rec)
        if ok:
            _notify_mark(key)
    except Exception as e:
        log(f"告警处理异常 {name} {ip}: {e}\n{traceback.format_exc()[:300]}")


def poll_alerts(conf):
    while True:
        try:
            devices = load_devices(conf)
            alerts = [a for a in prom_alerts(conf) if a.get("state") == "firing"]
            with _lock:
                active = {_fp(a) for a in alerts}
                for k in list(NOTIFIED.keys()):
                    if k not in active:
                        NOTIFIED.pop(k, None)
                new = [a for a in alerts if _fp(a) not in NOTIFIED]
            # 落盘去重：不再 firing 且超过宽限期才算恢复 → 清记录（抖动不清）
            active_pairs = {"%s|%s" % (a.get("labels", {}).get("alertname", ""),
                                       a.get("labels", {}).get("ip", "")) for a in alerts}
            gone = _notify_clear_gone(active_pairs, conf)
            if gone:
                log("告警已恢复，清除去重记录: " + ", ".join(gone[:5]))

            groups = {}
            for a in new:
                l = a.get("labels", {})
                groups.setdefault((l.get("alertname", ""), l.get("ip", "")), []).append(a)

            ordered = sorted(groups.items(), key=lambda x: (0 if x[1][0]["labels"].get("severity") == "critical" else 1, -len(x[1])))

            # ---- 离线告警推送前确认 ----
            # 设备已恢复就不再 firing → 直接从待确认队列丢弃，一条钉钉都不发。
            # 注意：待确认的组**不能**写进 NOTIFIED，否则下一轮不再算 new，
            # 确认轮数永远攒不满。
            active_groups = set(groups.keys())
            rounds = max(1, int(conf.get("alert_confirm_rounds", CONFIRM_ROUNDS_DEFAULT)))
            with _lock:
                for k in list(PENDING):
                    if k not in active_groups:
                        PENDING.pop(k, None)

            confirmed = []
            for (name, ip), items in ordered:
                if name in CONFIRM_ALERTS:
                    with _lock:
                        p = PENDING.get((name, ip)) or {"rounds": 0, "first": time.time()}
                        p["rounds"] += 1
                        PENDING[(name, ip)] = p
                    if p["rounds"] < rounds:
                        log(f"告警待确认（{p['rounds']}/{rounds} 轮）：{name} {ip}")
                        continue
                    if not _recheck_device_up(conf, ip):
                        log(f"推送前复核：{name} {ip} 当前 h3c_device_up>=1"
                            f"（设备已恢复），跳过推送")
                        with _lock:
                            PENDING.pop((name, ip), None)
                        continue
                confirmed.append(((name, ip), items))

            sent = 0
            for (name, ip), items in confirmed:
                if sent >= MAX_PER_CYCLE or not _rate_ok():
                    break
                key = "%s|%s" % (name, ip)
                due, rec = _notify_due(key, conf)
                with _lock:
                    # 无论最终是否推送都记进 NOTIFIED，避免下轮又把它当新告警捞出来
                    for a in items:
                        NOTIFIED[_fp(a)] = time.time()
                if not due:
                    log(f"已抑制（同类 {conf.get('alert_notify_interval_hours', 24)}h 内已推 "
                        f"{int(rec.get('count', 1))} 次，未恢复）: {name} {ip}")
                    continue
                with _lock:
                    SENT_HISTORY.append(time.time())
                threading.Thread(target=_group_worker,
                                 args=(conf, devices, name, ip, items, key, rec),
                                 daemon=True).start()
                sent += 1
            if confirmed and sent == 0:
                log(f"本轮 {len(confirmed)} 条已确认告警被限流跳过，下轮重试")
        except Exception as e:
            log(f"告警轮询异常: {e}\n{traceback.format_exc()[:400]}")
        time.sleep(conf.get("alert_poll_seconds", 30))


# ----------------------------------------------------------------------------
# 巡检报告
# ----------------------------------------------------------------------------
def gen_report(conf):
    devices = load_devices(conf)
    now = datetime.now()
    rows = []
    total_ports = up_ports = down_ports = 0
    dev_up = 0
    for d in devices:
        ip = d["ip"]
        up = prom_query(conf, f'h3c_device_up{{ip="{ip}"}}')
        is_up = up and up[0]["value"][1] == "1"
        if is_up:
            dev_up += 1
        cpu = prom_query(conf, f'max(h3c_cpu_usage_percent{{ip="{ip}"}})')
        mem = prom_query(conf, f'max(h3c_mem_usage_percent{{ip="{ip}"}})')
        temp = prom_query(conf, f'max(h3c_temperature_celsius{{ip="{ip}"}})')
        oper = prom_query(conf, f'count(h3c_if_oper_status{{ip="{ip}"}} == 1)')
        adm = prom_query(conf, f'count(h3c_if_admin_status{{ip="{ip}"}} == 1)')
        down = prom_query(conf, f'count(h3c_if_oper_status{{ip="{ip}"}} == 2 and h3c_if_admin_status{{ip="{ip}"}} == 1)')
        upn = int(float(oper[0]["value"][1])) if oper else 0
        admn = int(float(adm[0]["value"][1])) if adm else 0
        downn = int(float(down[0]["value"][1])) if down else 0
        total_ports += admn
        up_ports += upn
        down_ports += downn
        hc = prom_query(conf, f'max(h3c_uptime_seconds{{ip="{ip}"}})')
        uptime_d = (float(hc[0]["value"][1]) / 86400) if hc else 0
        rows.append({
            "ip": ip, "model": d["model"], "role": d["role"], "loc": d["location"],
            "up": is_up,
            "cpu": (cpu[0]["value"][1] if cpu else "-"),
            "mem": (mem[0]["value"][1] if mem else "-"),
            "temp": (temp[0]["value"][1] if temp else "-"),
            "upn": upn, "admn": admn, "downn": downn,
            "uptime": f"{uptime_d:.1f}天" if uptime_d else "-",
        })

    # ---- PVE 虚拟化主机 ----
    pve_rows = []
    for h in conf.get("pve_hosts", []):
        hip = h["ip"]

        def q1(expr):
            r = prom_query(conf, expr)
            return r[0]["value"][1] if r else "-"

        pup = prom_query(conf, f'pve_up{{id=~"node/.+",ip="{hip}"}}')
        pve_rows.append({
            "ip": hip,
            "host": h.get("host", ""),
            "up": bool(pup and pup[0]["value"][1] == "1"),
            "cpu": q1(f'pve_cpu_usage_ratio{{id=~"node/.+",ip="{hip}"}} * 100'),
            "mem": q1(f'(pve_memory_usage_bytes{{id=~"node/.+",ip="{hip}"}} / pve_memory_size_bytes{{id=~"node/.+",ip="{hip}"}}) * 100'),
            "disk": q1(f'(pve_disk_usage_bytes{{id=~"node/.+",ip="{hip}"}} / pve_disk_size_bytes{{id=~"node/.+",ip="{hip}"}}) * 100'),
            "gup": q1(f'count(pve_up{{id=~"(qemu|lxc)/.+",ip="{hip}"}} == 1)'),
            "gtot": q1(f'count(pve_up{{id=~"(qemu|lxc)/.+",ip="{hip}"}})'),
        })

    alerts = [a for a in prom_alerts(conf) if a.get("state") == "firing"]
    crit = [a for a in alerts if a.get("labels", {}).get("severity") == "critical"]
    warns = [a for a in alerts if a.get("labels", {}).get("severity") == "warning"]
    heals = load_recent_heals(24)

    def color(v, warn, crit_):
        try:
            x = float(v)
        except Exception:
            return "#888"
        if x >= crit_:
            return "#C0392B"
        if x >= warn:
            return "#E67E22"
        return "#27AE60"

    trs = []
    for r in rows:
        st = ('<span style="color:#27AE60">●在线</span>' if r["up"]
              else '<span style="color:#C0392B">●离线</span>')
        trs.append(
            f"<tr><td>{st}</td><td>{r['ip']}</td><td>{r['role']}</td><td>{r['model']}</td>"
            f"<td>{r['loc']}</td>"
            f"<td style='color:{color(r['cpu'],80,95)}'>{r['cpu']}</td>"
            f"<td style='color:{color(r['mem'],85,95)}'>{r['mem']}</td>"
            f"<td style='color:{color(r['temp'],65,75)}'>{r['temp']}</td>"
            f"<td>{r['upn']}/{r['admn']}</td><td>{r['downn']}</td><td>{r['uptime']}</td></tr>")

    pve_trs = []
    for r in pve_rows:
        st = ('<span style="color:#27AE60">●在线</span>' if r["up"]
              else '<span style="color:#C0392B">●离线</span>')
        pve_trs.append(
            f"<tr><td>{st}</td><td>{r['ip']}</td><td>{r['host']}</td>"
            f"<td style='color:{color(r['cpu'],80,95)}'>{r['cpu']}</td>"
            f"<td style='color:{color(r['mem'],90,96)}'>{r['mem']}</td>"
            f"<td style='color:{color(r['disk'],85,92)}'>{r['disk']}</td>"
            f"<td>{r['gup']}/{r['gtot']}</td></tr>")

    # 未纳管 PVE 时不渲染该板块
    pve_block = ""
    if pve_rows:
        pve_block = ("<h3 style=\"margin:22px 0 8px;font-size:15px\">PVE 虚拟化主机</h3>\n"
                     "<div class=\"wrap\"><table>\n"
                     "<tr><th>状态</th><th>IP</th><th>主机名</th><th>CPU%</th><th>内存%</th>"
                     "<th>存储%</th><th>运行中/全部 虚拟机</th></tr>\n"
                     + "".join(pve_trs) + "\n</table></div>")

    # ---- 服务器硬件（带外管理 / BMC）----
    srv_rows = []
    health_txt = {0: "正常", 1: "预警", 2: "严重"}
    for s in (prom_query(conf, "bmc_up") or []):
        m = s.get("metric", {})
        sip = m.get("ip", "")

        def sq(expr, ip=sip):
            r = prom_query(conf, expr)
            return r[0]["value"][1] if r else "-"

        hv = sq(f'max(bmc_health{{ip="{sip}"}})')
        try:
            hv_n = int(float(hv))
        except Exception:
            hv_n = -1
        srv_rows.append({
            "ip": sip, "host": m.get("host", ""), "model": m.get("model", ""),
            "role": m.get("role", ""), "up": s["value"][1] == "1",
            "health": health_txt.get(hv_n, "无数据"), "health_n": hv_n,
            "watt": sq(f'bmc_power_consumed_watts{{ip="{sip}"}}'),
            "tmax": sq(f'max(bmc_temperature_celsius{{ip="{sip}"}})'),
            "disk": sq(f'bmc_disk_count{{ip="{sip}"}}'),
            "diskbad": sq(f'bmc_disk_unhealthy{{ip="{sip}"}}'),
            "vols": sq(f'bmc_volume_unhealthy{{ip="{sip}"}}'),
            "dimms": sq(f'bmc_dimm_unhealthy{{ip="{sip}"}}'),
            "cpus": sq(f'bmc_cpu_unhealthy{{ip="{sip}"}}'),
            "psus": sq(f'bmc_psu_unhealthy{{ip="{sip}"}}'),
        })

    def badc(v):
        try:
            return "#C0392B" if float(v) > 0 else "#27AE60"
        except Exception:
            return "#888"

    srv_trs = []
    for r in srv_rows:
        st = ('<span style="color:#27AE60">●在线</span>' if r["up"]
              else '<span style="color:#C0392B">●不可达</span>')
        hcolor = {0: "#27AE60", 1: "#E67E22", 2: "#C0392B"}.get(r["health_n"], "#888")
        srv_trs.append(
            f"<tr><td>{st}</td><td>{r['ip']}</td><td>{r['host']}</td><td>{r['role']}</td>"
            f"<td>{r['model']}</td>"
            f"<td style='color:{hcolor}'>{r['health']}</td>"
            f"<td style='color:{badc(r['diskbad'])}'>{r['disk']} / {r['diskbad']}</td>"
            f"<td style='color:{badc(r['vols'])}'>{r['vols']}</td>"
            f"<td style='color:{badc(r['dimms'])}'>{r['dimms']}</td>"
            f"<td style='color:{badc(r['cpus'])}'>{r['cpus']}</td>"
            f"<td style='color:{badc(r['psus'])}'>{r['psus']}</td>"
            f"<td style='color:{color(r['tmax'], 70, 85)}'>{r['tmax']}</td>"
            f"<td>{r['watt']}</td></tr>")

    srv_up = sum(1 for r in srv_rows if r["up"])
    srv_bad = sum(1 for r in srv_rows if r["health_n"] > 0)
    srv_block = ""
    if srv_rows:
        srv_block = ("<h3 style=\"margin:22px 0 8px;font-size:15px\">服务器硬件（带外管理）"
                     f" — 异常 {srv_bad}/{len(srv_rows)} 台</h3>\n"
                     "<div class=\"wrap\"><table>\n"
                     "<tr><th>状态</th><th>带外地址</th><th>主机名</th><th>角色</th><th>型号</th>"
                     "<th>硬件健康</th><th>磁盘(总/异常)</th><th>逻辑盘异常</th><th>内存条异常</th>"
                     "<th>CPU异常</th><th>电源异常</th><th>最高温度℃</th><th>功耗W</th></tr>\n"
                     + "".join(srv_trs) + "\n</table></div>")

    alert_html = "".join(
        f"<li><b style='color:{'#C0392B' if a['labels'].get('severity') == 'critical' else '#E67E22'}'>"
        f"{a['labels'].get('severity','')}</b> {a['labels'].get('alertname','')} "
        f"[{a['labels'].get('ip','')}] — {a['annotations'].get('description','')}</li>"
        for a in sorted(alerts, key=lambda x: (x['labels'].get('severity', '') != 'critical',
                                               x['labels'].get('alertname', '')))) or "<li>无活动告警 ✅</li>"

    heal_html = "".join(
        f"<li>{h.get('ts','')} &nbsp;<b>{h.get('ip','')}</b> {h.get('action','')} "
        f"{h.get('ifname','')} — {'✅ 成功' if h.get('ok') else '❌ 失败'}</li>"
        for h in heals[-20:]) or "<li>近 24 小时无自愈动作</li>"

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>网络与服务器硬件健康巡检报告 {now.strftime('%Y-%m-%d')}</title>
<style>
body{{font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;background:#f5f7fa;margin:0;padding:24px;color:#2c3e50}}
h1{{font-size:22px;margin:0 0 4px}} .sub{{color:#7f8c8d;font-size:13px;margin-bottom:18px}}
.cards{{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:20px}}
.card{{background:#fff;border-radius:10px;padding:16px 22px;box-shadow:0 1px 4px rgba(0,0,0,.06);min-width:130px}}
.card .n{{font-size:26px;font-weight:600}} .card .l{{font-size:12px;color:#7f8c8d;margin-top:4px}}
table{{width:100%;border-collapse:collapse;background:#fff;border-radius:10px;overflow:hidden;box-shadow:0 1px 4px rgba(0,0,0,.06);font-size:13px}}
th{{background:#34495e;color:#fff;padding:10px 8px;text-align:left;font-weight:500;white-space:nowrap}}
td{{padding:9px 8px;border-bottom:1px solid #eef1f5;white-space:nowrap}}
tr:hover td{{background:#f8fafc}}
ul{{background:#fff;border-radius:10px;padding:16px 16px 16px 34px;box-shadow:0 1px 4px rgba(0,0,0,.06);font-size:13px}}
.wrap{{overflow-x:auto}}
</style></head><body>
<h1>网络与服务器硬件健康巡检报告</h1>
<div class="sub">生成时间：{now.strftime('%Y-%m-%d %H:%M:%S')} ｜ 数据源：Prometheus + H3C SNMP Exporter + BMC Redfish Exporter ｜ 平台：192.0.2.200</div>
<div class="cards">
  <div class="card"><div class="n">{dev_up}/{len(rows)}</div><div class="l">设备在线</div></div>
  <div class="card"><div class="n">{up_ports}</div><div class="l">UP 端口</div></div>
  <div class="card"><div class="n" style="color:{'#C0392B' if down_ports else '#27AE60'}">{down_ports}</div><div class="l">异常 Down 端口</div></div>
  <div class="card"><div class="n">{len(alerts)}</div><div class="l">活动告警</div></div>
  <div class="card"><div class="n" style="color:{'#C0392B' if crit else '#27AE60'}">{len(crit)}</div><div class="l">严重告警 critical</div></div>
  <div class="card"><div class="n" style="color:{'#E67E22' if warns else '#27AE60'}">{len(warns)}</div><div class="l">警告 warning</div></div>
  <div class="card"><div class="n" style="color:{'#C0392B' if srv_up < len(srv_rows) else '#27AE60'}">{srv_up}/{len(srv_rows)}</div><div class="l">服务器硬件在线</div></div>
  <div class="card"><div class="n">{len(heals)}</div><div class="l">24h 自愈动作</div></div>
</div>
<div class="wrap"><table>
<tr><th>状态</th><th>IP</th><th>角色</th><th>型号</th><th>位置</th><th>CPU%</th><th>内存%</th><th>温度℃</th><th>UP/配置端口</th><th>异常Down</th><th>运行时长</th></tr>
{''.join(trs)}
</table></div>
{pve_block}
{srv_block}
<h3 style="margin:20px 0 8px;font-size:15px">活动告警明细（critical 已推送钉钉，warning 仅统计）</h3>
<ul>{alert_html}</ul>
<h3 style="margin:20px 0 8px;font-size:15px">近 24 小时自愈动作</h3>
<ul>{heal_html}</ul>
<div class="sub" style="margin-top:18px">—— 由 H3C AI 运维中台自动生成 ｜ 深度分析请在钉钉群 @机器人</div>
</body></html>"""

    os.makedirs(conf["report_dir"], exist_ok=True)
    day = now.strftime("%Y-%m-%d")
    with open(os.path.join(conf["report_dir"], "index.html"), "w", encoding="utf-8") as f:
        f.write(html)
    with open(os.path.join(conf["report_dir"], f"health-{day}.html"), "w", encoding="utf-8") as f:
        f.write(html)
    url = conf["report_url"].rstrip("/") + "/"
    log(f"已生成巡检报告 {url}")
    return url, dev_up, len(rows), len(crit), len(warns), down_ports


def pve_summary(conf):
    lines = []
    for h in conf.get("pve_hosts", []):
        ip = h["ip"]
        up = prom_query(conf, f'pve_up{{id=~"node/.+",ip="{ip}"}}')
        ok = bool(up and up[0]["value"][1] == "1")
        g = prom_query(conf, f'count(pve_up{{id=~"(qemu|lxc)/.+",ip="{ip}"}} == 1)')
        t = prom_query(conf, f'count(pve_up{{id=~"(qemu|lxc)/.+",ip="{ip}"}})')
        lines.append(f"  - {h.get('host', ip)}：{'🟢 在线' if ok else '🔴 离线'}｜虚拟机 "
                     f"{(g[0]['value'][1] if g else '-')}/{(t[0]['value'][1] if t else '-')} 运行")
    return "\n".join(lines)


def srv_summary(conf):
    """服务器硬件（带外管理）摘要，供钉钉日报/互动指令使用。"""
    lines = []
    for s in (prom_query(conf, "bmc_up") or []):
        m = s.get("metric", {})
        ip = m.get("ip", "")

        def q(expr, _ip=ip):
            r = prom_query(conf, expr)
            return r[0]["value"][1] if r else "-"

        host = m.get("host", ip)
        if s["value"][1] != "1":
            lines.append(f"  - {host}：🔴 带外管理口不可达")
            continue
        hv = q('max(bmc_health{ip="%s"})' % ip)
        try:
            hv_n = int(float(hv))
        except Exception:
            hv_n = -1
        mark = {0: "🟢", 1: "🟠", 2: "🔴"}.get(hv_n, "⚪")
        txt = {0: "正常", 1: "预警", 2: "严重"}.get(hv_n, "无数据")
        disk_bad, extra = q('bmc_disk_unhealthy{ip="%s"}' % ip), ""
        try:
            if float(disk_bad) > 0:
                extra = f"｜⚠️ 异常磁盘 {disk_bad} 块"
        except Exception:
            pass
        ndisk = q('bmc_disk_count{ip="%s"}' % ip)
        watt = q('bmc_power_consumed_watts{ip="%s"}' % ip)
        tmax = q('max(bmc_temperature_celsius{ip="%s"})' % ip)
        lines.append(f"  - {host}（{m.get('role','')}）：{mark} {txt}{extra}"
                     f"｜磁盘 {ndisk} 块｜功耗 {watt}W｜最高温 {tmax}℃")
    return "\n".join(lines)


def push_daily_report(conf):
    try:
        url, up, total, crit, warns, downs = gen_report(conf)
        pve_txt = pve_summary(conf)
        srv_txt = srv_summary(conf)
        if pve_txt:
            title = "网络与虚拟化平台巡检日报"
            head = (f"**H3C 网络设备**\n"
                    f"- 设备在线：**{up}/{total}**\n"
                    f"- 异常 Down 端口：**{downs}**\n\n"
                    f"**PVE 虚拟化平台**\n{pve_txt}\n\n")
        else:
            title = "H3C 网络健康巡检日报"
            head = (f"- 设备在线：**{up}/{total}**\n"
                    f"- 异常 Down 端口：**{downs}**\n\n")
        if srv_txt:
            head += f"**服务器硬件（带外管理）**\n{srv_txt}\n\n"
        md = (f"### 📋 {title}（{datetime.now().strftime('%Y-%m-%d')}）\n\n"
              f"{head}"
              f"**告警**\n"
              f"- 严重告警（critical）：**{crit}**\n"
              f"- 警告告警（warning）：**{warns}**\n\n"
              f"👉 [点击查看完整网页版报告]({url})\n\n"
              f"> 由运维中台自动生成 ｜ 深度分析可 @机器人")
        dd_send(conf, title, md)
    except Exception as e:
        log(f"日报生成失败: {e}\n{traceback.format_exc()[:400]}")


# ----------------------------------------------------------------------------
# 钉钉互动（Stream 模式）
# ----------------------------------------------------------------------------
HELP_TEXT = (
    "**可用指令**\n"
    "- `分析 <IP>`：对该设备做体检+AI根因分析\n"
    "- `状态`：全网设备健康概览\n"
    "- `硬件`：服务器带外管理（BMC）硬件健康概览\n"
    "- `巡检` / `报告`：立即生成并返回网页报告链接\n"
    "- `修复 <IP> 端口 <接口名> up`：对端口执行 undo shutdown（低风险，自动）\n"
    "- `修复 <IP> 端口 <接口名> poe`：重启该端口 PoE 供电（低风险，自动）\n"
    "- `修复 <IP> 清mac`：清空该设备动态 MAC 表（低风险，自动）\n"
    "- `阈值 cpu <值>`：调整 CPU 告警阈值\n"
    "- `帮助`：显示本说明"
)


def bot_static_reply(conf, text):
    # 群里 @机器人 时，正文常带 @提及前缀，先清洗
    t = re.sub(r"^(@[^\s，,]+[\s，,]*)+", "", text or "").strip()
    devices = load_devices(conf)
    low = t.lower()

    if not t:
        return HELP_TEXT

    if low in ("帮助", "help", "?", "？", "指令"):
        return HELP_TEXT

    if t.startswith("状态") or low == "status":
        lines = ["**H3C 全网状态**\n"]
        for d in devices:
            ip = d["ip"]
            up = prom_query(conf, f'h3c_device_up{{ip="{ip}"}}')
            ok = up and up[0]["value"][1] == "1"
            mark = "🟢" if ok else "🔴"
            extra = ""
            if ok:
                cpu = prom_query(conf, f'max(h3c_cpu_usage_percent{{ip="{ip}"}})')
                mem = prom_query(conf, f'max(h3c_mem_usage_percent{{ip="{ip}"}})')
                dn = prom_query(conf, f'count(h3c_if_oper_status{{ip="{ip}"}} == 2 and h3c_if_admin_status{{ip="{ip}"}} == 1)')
                extra = (f" CPU {cpu[0]['value'][1] if cpu else '-'}%"
                         f" 内存 {mem[0]['value'][1] if mem else '-'}%"
                         f" 异常Down {dn[0]['value'][1] if dn else 0}")
            lines.append(f"{mark} `{ip}` {d['role']}{extra}")
        pve_lines = []
        for h in conf.get("pve_hosts", []):
            hip = h["ip"]
            pu = prom_query(conf, f'pve_up{{id=~"node/.+",ip="{hip}"}}')
            ok = bool(pu and pu[0]["value"][1] == "1")
            mark = "🟢" if ok else "🔴"
            extra = ""
            if ok:
                cp = prom_query(conf, f'pve_cpu_usage_ratio{{id=~"node/.+",ip="{hip}"}} * 100')
                mm = prom_query(conf, f'(pve_memory_usage_bytes{{id=~"node/.+",ip="{hip}"}} / pve_memory_size_bytes{{id=~"node/.+",ip="{hip}"}}) * 100')
                dd = prom_query(conf, f'(pve_disk_usage_bytes{{id=~"node/.+",ip="{hip}"}} / pve_disk_size_bytes{{id=~"node/.+",ip="{hip}"}}) * 100')
                g = prom_query(conf, f'count(pve_up{{id=~"(qemu|lxc)/.+",ip="{hip}"}} == 1)')
                t2 = prom_query(conf, f'count(pve_up{{id=~"(qemu|lxc)/.+",ip="{hip}"}})')
                extra = (f" CPU {float(cp[0]['value'][1]):.1f}%/内存 {float(mm[0]['value'][1]):.1f}%"
                         f"/存储 {float(dd[0]['value'][1]):.1f}%"
                         f" 虚机 {g[0]['value'][1] if g else '-'}/{t2[0]['value'][1] if t2 else '-'} 运行"
                         if cp and mm and dd else "")
            pve_lines.append(f"{mark} `{hip}` {h.get('host','')}{extra}")

        if pve_lines:
            lines.append("\n**PVE 虚拟化平台**")
            lines.extend(pve_lines)

        sv_txt = srv_summary(conf)
        if sv_txt:
            lines.append("\n**服务器硬件（带外管理）**")
            lines.append(sv_txt)

        al = [a for a in prom_alerts(conf) if a.get("state") == "firing"]
        lines.append(f"\n活动告警：**{len(al)}** 条")
        return "\n".join(lines)

    if t.startswith("硬件") or low in ("hw", "server", "服务器"):
        txt = srv_summary(conf)
        if not txt:
            return "尚未纳管服务器带外管理口（BMC）。"
        bmc_al = [a for a in prom_alerts(conf) if a.get("state") == "firing"
                  and str(a.get("labels", {}).get("alertname", "")).startswith("Bmc")]
        out = ["**服务器硬件（带外管理）状态**\n", txt]
        if bmc_al:
            out.append("\n**硬件相关告警**")
            out += [f"- {a['labels'].get('severity','')} {a['labels'].get('alertname','')} "
                    f"[{a['labels'].get('ip','')}]" for a in bmc_al[:15]]
        else:
            out.append("\n硬件相关告警：无 ✅")
        return "\n".join(out)

    if t.startswith("巡检") or t.startswith("报告"):
        url, up, total, crit, warns, downs = gen_report(conf)
        return (f"**巡检完成**\n\n- 设备在线 {up}/{total}\n- 异常Down端口 {downs}\n"
                f"- 严重告警 {crit}\n- 警告告警 {warns}\n\n👉 [网页版报告]({url})")

    if t.startswith("分析"):
        m = re.search(r"(\d+\.\d+\.\d+\.\d+)", t)
        if not m:
            return "请指定设备 IP，例如：`分析 198.51.100.2`"
        ip = m.group(1)
        d = dev_by_ip(devices, ip)
        if not d:
            return f"未找到设备 {ip}"
        ctx = [f"设备 {ip} {d['role']} {d['model']} 位置:{d['location']}"]
        for q, label in [("h3c_device_up", "SNMP可达"),
                         ("max(h3c_cpu_usage_percent)", "CPU%"),
                         ("max(h3c_mem_usage_percent)", "内存%"),
                         ("max(h3c_temperature_celsius)", "温度℃"),
                         ("max(h3c_uptime_seconds)", "运行秒数")]:
            r = prom_query(conf, f'{q}{{ip="{ip}"}}')
            if r:
                ctx.append(f"{label}: {r[0]['value'][1]}")
        dn = prom_query(conf, f'count(h3c_if_oper_status{{ip="{ip}"}} == 2 and h3c_if_admin_status{{ip="{ip}"}} == 1)')
        ctx.append(f"管理up但down端口数: {dn[0]['value'][1] if dn else 0}")
        fl = prom_query(conf, f'topk(5, changes(h3c_if_oper_status{{ip="{ip}"}}[30m]))')
        if fl:
            ctx.append("近30分钟端口状态变化Top5: " + ", ".join(
                f"{x['metric'].get('ifname')}={x['value'][1]}" for x in fl))
        al = [a for a in prom_alerts(conf)
              if a.get("state") == "firing" and a.get("labels", {}).get("ip") == ip]
        ctx.append("该设备当前告警: " + ("; ".join(
            a["labels"].get("alertname", "") for a in al) if al else "无"))
        return "**🤖 AI 设备分析（" + ip + "）**\n\n" + llm_chat(
            conf, "请分析该设备健康状况：\n" + "\n".join(ctx))

    if t.startswith("阈值"):
        m = re.match(r"阈值\s*(cpu|内存|mem|温度|temp)\s*(\d+)", t)
        if not m:
            return "格式：`阈值 cpu 85` / `阈值 内存 90` / `阈值 温度 70`"
        key, val = m.group(1), m.group(2)
        return adjust_threshold(conf, key, val)

    if t.startswith("修复"):
        return handle_repair(conf, devices, t)

    return llm_chat(conf, "网络运维相关提问：" + t)


def adjust_threshold(conf, key, val):
    mapping = {
        "cpu": ("H3CCpuHigh", "h3c_cpu_usage_percent", 80),
        "内存": ("H3CMemoryHigh", "h3c_mem_usage_percent", 85),
        "mem": ("H3CMemoryHigh", "h3c_mem_usage_percent", 85),
        "温度": ("H3CTemperatureHigh", "h3c_temperature_celsius", 65),
        "temp": ("H3CTemperatureHigh", "h3c_temperature_celsius", 65),
    }
    if key not in mapping:
        return "不支持的指标"
    alertname, metric, _ = mapping[key]
    path = conf["rules_file"]
    try:
        with open(path, encoding="utf-8") as f:
            content = f.read()
        pat = re.compile(r"(alert:\s*" + alertname + r"\b[\s\S]*?expr:\s*.*?" +
                         re.escape(metric) + r"\)\s*>\s*)(\d+(?:\.\d+)?)")
        new, n = pat.subn(lambda m: m.group(1) + str(val), content)
        if n == 0:
            return f"未匹配到 {alertname} 的阈值，请检查规则文件"
        with open(path, "w", encoding="utf-8") as f:
            f.write(new)
        requests.post(conf["prometheus_url"].rstrip("/") + "/-/reload", timeout=10)
        log(f"阈值调整 {alertname} -> {val}")
        return f"✅ 已将 **{alertname}** 阈值调整为 `{val}`，Prometheus 已重载规则。"
    except Exception as e:
        return f"阈值调整失败：{e}"


def handle_repair(conf, devices, t):
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)", t)
    if not m:
        return "请指定设备 IP，例如：`修复 198.51.100.2 端口 GigabitEthernet1/0/5 up`"
    ip = m.group(1)
    if not dev_by_ip(devices, ip):
        return f"未找到设备 {ip}"
    if "清mac" in t or "清MAC" in t:
        ok, out = perform_action(conf, devices, ip, "clear_mac")
        return ("✅ 已清空动态 MAC 表\n```\n" + out[-400:] + "\n```") if ok else f"❌ 执行失败：{out}"
    im = re.search(r"(端口|接口|port)\s*(\S+)", t)
    if not im:
        return "请指定端口，例如：`修复 198.51.100.2 端口 GigabitEthernet1/0/5 up`"
    ifname = im.group(2)
    if "poe" in t.lower():
        ok, out = perform_action(conf, devices, ip, "poe_reset", ifname)
        return (f"✅ 已重启 {ifname} 的 PoE 供电\n```\n" + out[-400:] + "\n```") if ok else f"❌ 失败：{out}"
    if "up" in t.lower() or "开启" in t:
        ok, out = perform_action(conf, devices, ip, "undo_shutdown", ifname)
        return (f"✅ 已对 {ifname} 执行 undo shutdown\n```\n" + out[-400:] + "\n```") if ok else f"❌ 失败：{out}"
    if "down" in t.lower() or "关闭" in t:
        return (f"⚠️ `shutdown {ifname}` 属高风险操作（会中断该端口业务），"
                f"请回复 `确认修复 {ip} 端口 {ifname} down` 以执行。")
    return "未识别的修复动作，支持：up / down / poe / 清mac"


def start_dingtalk_bot(conf):
    cid = conf.get("dingtalk_client_id")
    secret = conf.get("dingtalk_client_secret")
    if not cid or not secret or "*" in secret:
        log("钉钉互动机器人未启用（缺少完整 Client Secret），仅启用群机器人单向推送。")
        return

    def runner():
        try:
            import dingtalk_stream
            from dingtalk_stream import AckMessage

            credential = dingtalk_stream.Credential(cid, secret)
            client = dingtalk_stream.DingTalkStreamClient(credential)

            class Handler(dingtalk_stream.ChatbotHandler):
                async def process(self, callback):
                    try:
                        msg = dingtalk_stream.ChatbotMessage.from_dict(callback.data)
                        text = (msg.text.content or "").strip()
                        log(f"钉钉收到消息: {text}")
                        reply = bot_static_reply(conf, text)
                        self.reply_markdown("H3C 运维助手", reply, msg)
                    except Exception as e:
                        log(f"钉钉消息处理异常: {e}")
                    return AckMessage.STATUS_OK, "OK"

            client.register_callback_handler(
                dingtalk_stream.chatbot.ChatbotMessage.TOPIC, Handler())
            log("钉钉互动机器人已启动（Stream 模式）")
            client.start_forever()
        except Exception as e:
            log(f"钉钉互动机器人启动失败: {e}")

    threading.Thread(target=runner, daemon=True).start()


# ----------------------------------------------------------------------------
# 定时任务
# ----------------------------------------------------------------------------
def scheduler(conf):
    last_day = None
    while True:
        try:
            now = datetime.now()
            hhmm = conf.get("daily_report_time", "08:00")
            if (conf.get("daily_report_enabled", True)
                    and now.strftime("%H:%M") == hhmm
                    and last_day != now.strftime("%Y-%m-%d")):
                last_day = now.strftime("%Y-%m-%d")
                push_daily_report(conf)
            # 每小时刷新一次报告页面
            if now.minute == 0:
                try:
                    gen_report(conf)
                except Exception:
                    pass
        except Exception as e:
            log(f"调度异常: {e}")
        time.sleep(30)


# ----------------------------------------------------------------------------
# 简易 HTTP 健康接口
# ----------------------------------------------------------------------------
class Health(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        c = load_conf()
        al = prom_alerts(c)
        body = json.dumps({
            "service": "h3c-aiops",
            "time": datetime.now().isoformat(),
            "alerts": len([a for a in al if a.get("state") == "firing"]),
        }, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)


def main():
    conf = load_conf()
    log("H3C AI 运维中台启动")
    threading.Thread(target=poll_alerts, args=(conf,), daemon=True).start()
    threading.Thread(target=scheduler, args=(conf,), daemon=True).start()
    start_dingtalk_bot(conf)
    try:
        gen_report(conf)
    except Exception as e:
        log(f"初始报告生成失败: {e}")
    ThreadingHTTPServer(("203.0.113.0", conf.get("http_port", 8000)), Health).serve_forever()


if __name__ == "__main__":
    main()
