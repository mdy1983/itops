# -*- coding: utf-8 -*-
"""monitor_ack.py — 人工确认「无异常」 + 告警静默

场景
----
巡检发了钉钉告警，运维到现场/看画面判断「这个异常其实无所谓」，
在钉钉里点告警消息上的 **✅ 确认无异常** 按钮：

  1. 该 (目标, 屏号, 异常类型) 进入静默期 —— 期间不再发钉钉告警（报表照常记录该异常）
  2. 群里发一条「人工确认无异常 / 告警已解除」通知，附 **↩️ 撤销确认** 按钮
  3. 撤销：点通知里的按钮，或在群里发指令「取消确认 <目标名>」

为什么单独存 data/acks.json
--------------------------
巡检进程每轮整文件读-改-写 state.json；确认动作来自另一个进程（报表 HTTP 服务）。
若共用 state.json，两边同时写会互相覆盖。acks.json 只有报表服务写、巡检进程只读，
天然没有这个竞争。

按钮 token
----------
按钮 URL 形如 `http://<报表地址>/confirm?s=<token>`，token =
base64url(payload) + "." + HMAC-SHA256(payload, alert.ack_secret)[:16]，
payload = {"t": 目标名, "items": [[屏号, 异常类型], ...], "e": 过期时间戳}。
secret 在 config.json -> alert.ack_secret（安装时随机生成）。
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from pathlib import Path

import monitor_alert as alerting

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
ACK_PATH = DATA_DIR / "acks.json"

log = logging.getLogger("vncmon.ack")

# 异常类型的短标签（钉钉按钮标题要短）
SHORT_LABEL = {
    "blank": "白屏",
    "crash": "崩溃",
    "no_page": "无画面",
    "login": "登录页",
    "low_content": "内容缺失",
    "big_change": "画面变化",
    "fullscreen": "全屏",
    "scroll_stuck": "无法滑动",
    "capture_fail": "采集失败",
}

DEFAULT_SILENCE_HOURS = 24
DEFAULT_TOKEN_HOURS = 72
MAX_BUTTONS = 4


def short_label(kind: str) -> str:
    return SHORT_LABEL.get(kind, (kind or "异常")[:6])


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------
def load_acks() -> dict:
    """读确认表（顺带丢掉已过期的条目）。"""
    if not ACK_PATH.exists():
        return {}
    try:
        data = json.loads(ACK_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        log.warning("读取 acks.json 失败（按空处理）：%s", exc)
        return {}


def save_acks(data: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = ACK_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ACK_PATH)


def _parse_ts(s: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(str(s))
    except Exception:
        return None


def is_acked(name: str, screen, kind: str, now: dt.datetime | None = None,
             data: dict | None = None) -> bool:
    """该 (目标, 屏, 类型) 是否处于「人工确认无异常」静默期（含屏幕号 str/int 兼容）。"""
    now = now or dt.datetime.now()
    data = load_acks() if data is None else data
    per = data.get(name)
    if not isinstance(per, dict):
        return False
    info = per.get(str(screen)) or per.get(str(int(screen) if str(screen).isdigit() else screen))
    if not isinstance(info, dict):
        return False
    if kind and info.get("kind") and info.get("kind") != kind:
        return False
    until = _parse_ts(info.get("until", ""))
    if until is not None and now >= until:
        return False          # 已过期
    return True


def _prune(data: dict, now: dt.datetime) -> dict:
    """清掉过期条目，返回清理后的表。"""
    out: dict = {}
    for name, per in (data or {}).items():
        if not isinstance(per, dict):
            continue
        keep = {}
        for scr, info in per.items():
            if not isinstance(info, dict):
                continue
            until = _parse_ts(info.get("until", ""))
            if until is None or now < until:
                keep[scr] = info
        if keep:
            out[name] = keep
    return out


def add_acks(name: str, items, hours: int = DEFAULT_SILENCE_HOURS,
             by: str = "钉钉按钮") -> list:
    """登记确认，返回 [(屏号, 类型), ...]。"""
    now = dt.datetime.now()
    until = (now + dt.timedelta(hours=max(1, int(hours)))).isoformat(timespec="seconds")
    data = _prune(load_acks(), now)
    per = data.setdefault(name, {})
    added = []
    for screen, kind in items:
        per[str(int(screen))] = {
            "kind": kind,
            "at": now.isoformat(timespec="seconds"),
            "until": until,
            "by": by,
        }
        added.append((int(screen), kind))
    save_acks(data)
    if added:
        _push_platform("ack", name, added, by)      # 同步到统一监控平台
    return added


def remove_acks(name: str, items=None) -> list:
    """撤销确认；items 为空表示撤销该目标全部。返回 [(屏号, 类型), ...]。"""
    now = dt.datetime.now()
    data = _prune(load_acks(), now)
    per = data.get(name)
    if not isinstance(per, dict):
        return []
    removed = []
    if not items:
        for scr, info in per.items():
            removed.append((int(scr) if str(scr).isdigit() else scr, (info or {}).get("kind", "")))
        data.pop(name, None)
    else:
        for screen, kind in items:
            info = per.get(str(int(screen)))
            if isinstance(info, dict) and (not kind or info.get("kind") == kind):
                removed.append((int(screen), info.get("kind", "")))
                per.pop(str(int(screen)), None)
        if not per:
            data.pop(name, None)
    save_acks(data)
    if removed:
        _push_platform("undo", name, removed, "撤销确认")   # 平台状态恢复
    return removed



# --------------------------------------------------------------------------
# 人工确认 → 同步到 IT统一运维平台（网页状态改为「已确认」）
# --------------------------------------------------------------------------
def _push_platform(action: str, name: str, items=None, by: str = "钉钉按钮") -> None:
    """把确认/撤销同步给统一监控平台（失败只记日志，不影响本机流程）。"""
    try:
        cfg = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return
    pf = cfg.get("platform") or {}
    if not pf.get("enabled", True) or not pf.get("url"):
        return
    url = str(pf["url"]).rstrip("/") + "/api/exhibition/ack"
    hours = int((cfg.get("alert") or {}).get("ack_silence_hours", DEFAULT_SILENCE_HOURS))
    payload = {"target": name, "action": "ack" if action != "undo" else "undo",
               "items": [[int(s), str(k)] for s, k in (items or [])],
               "by": by, "hours": hours}
    try:
        import requests
        r = requests.post(url, json=payload,
                          headers={"X-Token": pf.get("token", "")}, timeout=6)
        ok = False
        try:
            ok = bool(r.json().get("ok"))
        except Exception:
            ok = r.status_code == 200
        log.info("同步确认到统一监控平台：%s %s -> %s", action, name[:24],
                 "成功" if ok else ("HTTP %s" % r.status_code))
    except Exception as exc:  # noqa: BLE001
        log.warning("同步确认到统一监控平台失败（忽略）：%s", exc)


def list_acks() -> list:
    """当前有效确认：[{target, screen, kind, until, at, by}]。"""
    now = dt.datetime.now()
    data = _prune(load_acks(), now)
    out = []
    for name, per in data.items():
        for scr, info in sorted(per.items(), key=lambda kv: str(kv[0])):
            out.append({
                "target": name,
                "screen": scr,
                "kind": (info or {}).get("kind", ""),
                "until": (info or {}).get("until", ""),
                "at": (info or {}).get("at", ""),
                "by": (info or {}).get("by", ""),
            })
    return out


# ---------------------------------------------------------------------------
# 按钮 token
# ---------------------------------------------------------------------------
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _sign(payload_b64: str, secret: str) -> str:
    return hmac.new(str(secret).encode("utf-8"), payload_b64.encode("ascii"),
                    hashlib.sha256).hexdigest()[:16]


def sign_token(target_name: str, items, secret: str,
               hours: int = DEFAULT_TOKEN_HOURS) -> str:
    payload = {
        "t": target_name,
        "items": [[int(s), str(k)] for s, k in items],
        "e": int(time.time() + max(1, int(hours)) * 3600),
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    b64 = _b64e(raw)
    return f"{b64}.{_sign(b64, secret)}"


def verify_token(token: str, secret: str) -> dict | None:
    """校验签名与有效期，返回 payload；不合法返回 None。"""
    try:
        b64, sig = str(token or "").split(".", 1)
    except ValueError:
        return None
    if not hmac.compare_digest(_sign(b64, secret), sig):
        return None
    try:
        payload = json.loads(_b64d(b64).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict) or not payload.get("t"):
        return None
    try:
        if int(payload.get("e") or 0) < int(time.time()):
            return None
    except Exception:
        return None
    return payload


def build_confirm_url(base_url: str, secret: str, target_name: str, items,
                      hours: int = DEFAULT_TOKEN_HOURS, action: str = "ack") -> str:
    tok = sign_token(target_name, items, secret, hours)
    sep = "&" if "?" in base_url else "?"
    return f"{base_url.rstrip('/')}/confirm{sep}s={tok}&a={action}"


def build_ack_buttons(base_url: str, secret: str, target_name: str, anomalies, total: int,
                      token_hours: int = DEFAULT_TOKEN_HOURS) -> list:
    """构造告警消息上的「确认无异常」按钮 [(标题, URL), ...]（最多 4 个）。"""
    items = [(int(a.screen_index), a.kind) for a in anomalies]
    if not items or not secret:
        return []
    btns = []
    if len(items) <= MAX_BUTTONS:
        for screen, kind in items:
            label = f"✅ {'屏%d ' % screen if total > 1 else ''}{short_label(kind)} 无异常"
            btns.append((label[:20],
                         build_confirm_url(base_url, secret, target_name, [(screen, kind)])))
        return btns
    # 异常较多：前 3 个单独确认 + 1 个「全部确认」
    for screen, kind in items[:3]:
        label = f"✅ {'屏%d ' % screen if total > 1 else ''}{short_label(kind)} 无异常"
        btns.append((label[:20],
                     build_confirm_url(base_url, secret, target_name, [(screen, kind)])))
    btns.append((f"✅ 全部 {len(items)} 处均无异常"[:20],
                 build_confirm_url(base_url, secret, target_name, items)))
    return btns


# ---------------------------------------------------------------------------
# 确认 / 撤销（报表服务与机器人共用）
# ---------------------------------------------------------------------------
def apply_confirm(token: str, secret: str, action: str = "ack", cfg: dict | None = None,
                  by: str = "钉钉按钮", base_url: str = "", notify: bool = True) -> tuple:
    """执行确认/撤销：改 acks.json + 发钉钉通知。

    返回 (ok, 摘要文本, 详情 dict)。
    """
    payload = verify_token(token, secret)
    if not payload:
        return False, "链接无效或已过期（请重新在最新告警里点按钮）", {}
    name = payload.get("t", "")
    items = [(int(s), str(k)) for s, k in (payload.get("items") or [])]
    if not items:
        return False, "链接里没有可确认的异常", {}
    cfg = cfg or {}
    hours = int((cfg.get("alert") or {}).get("ack_silence_hours", DEFAULT_SILENCE_HOURS))

    if str(action) == "undo":
        removed = remove_acks(name, items)
        if not removed:
            return False, f"{name} 的确认记录已不存在（可能已过期或已撤销）", {}
        detail = {"action": "undo", "target": name, "items": removed}
        text = (f"### ↩️ 已撤销人工确认\n\n"
                f"**目标**：{name}\n"
                f"**恢复告警**：{'、'.join(f'屏{s} {short_label(k)}' for s, k in removed)}\n"
                f"**时间**：{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                f"> 这些异常已恢复钉钉告警（若仍存在，下一轮巡检会重新告警）")
        if base_url:
            text += f"\n\n[👉 打开巡检总览查看处理结果]({base_url}/index.html)"
        if notify:
            _notify(cfg, f"撤销确认：{name}", text)
        log.info("撤销人工确认：%s %s", name, removed)
        return True, f"已撤销 {name} 的确认：{'、'.join(f'屏{s} {short_label(k)}' for s, k in removed)}", detail

    added = add_acks(name, items, hours=hours, by=by)
    detail = {"action": "ack", "target": name, "items": added, "hours": hours}
    until_txt = (dt.datetime.now() + dt.timedelta(hours=hours)).strftime("%m-%d %H:%M")
    lines = [
        "### ✅ 人工确认无异常（告警已解除）",
        "",
        f"**目标**：{name}",
        f"**确认内容**：{'、'.join(f'屏{s} {short_label(k)}' for s, k in added)}",
        f"**确认时间**：{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"**处理结果**：该告警已消除；同类异常在 **{hours} 小时**内不再发钉钉告警"
        f"（至 {until_txt}），期间仍会记录进网页报表。",
    ]
    if base_url:
        lines += ["", f"[👉 打开巡检总览查看处理结果]({base_url}/index.html)"]
    btns = []
    if notify and base_url and secret:
        btns = [("↩️ 撤销确认（恢复告警）",
                 build_confirm_url(base_url, secret, name, added, action="undo"))]
    if notify:
        _notify(cfg, f"人工确认无异常：{name}", "\n".join(lines), btns)
    log.info("人工确认无异常：%s %s（静默 %d 小时）", name, added, hours)
    return True, f"已确认 {name}：{'、'.join(f'屏{s} {short_label(k)}' for s, k in added)}（{hours} 小时内不再告警）", detail


def _notify(cfg: dict, title: str, text: str, buttons=None) -> bool:
    """发一条钉钉群消息（有按钮就发 actionCard）。"""
    al = (cfg or {}).get("alert") or {}
    hook = alerting.DingTalkWebhook(
        webhook_url=al.get("webhook_url", ""),
        secret=al.get("sign_secret", ""),
        at_mobiles=al.get("at_mobiles", []),
        at_all=False,
    )
    if buttons:
        return hook.send_action_card(title, text, buttons)
    return hook.send_markdown(title, text)


def gen_secret() -> str:
    return secrets.token_hex(16)
