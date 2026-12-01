# -*- coding: utf-8 -*-
"""
report_server.py — 巡检报表网页服务

把 shots/ 目录作为网站根目录对外提供 HTTP 访问，钉钉消息里的「查看详情」
链接就是指向它。静态部分只读；额外提供两个写操作接口：

    GET /confirm?s=<token>&a=ack|undo
        —— 钉钉告警消息上的「✅ 确认无异常」按钮指向这里（见 monitor_ack.py）

    GET /bot/refresh?target=<名字>&token=<T>   远程刷新某块屏并复查
    GET /bot/acks?token=<T>                    当前已人工确认的条目
    GET /bot/unack?target=<名字>&token=<T>     撤销人工确认
        —— 供 IT统一运维平台的「IT运维机器人」转发调用（唯一机器人架构）

用法：
    python report_server.py                # 用 config.json 里的 report 配置
    python report_server.py --port 8090
"""

from __future__ import annotations

import argparse
import functools
import json
import logging
import os
import sys
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
SHOTS_DIR = BASE_DIR / "shots"
LOG_DIR = BASE_DIR / "logs"

sys.path.insert(0, str(BASE_DIR))
import monitor_ack  # noqa: E402

log = logging.getLogger("report_server")

_bot_mod = None


def _bot():
    """惰性加载展厅问答机器人模块（复用它已有的目标匹配 / 刷新 / 确认逻辑）。"""
    global _bot_mod
    if _bot_mod is None:
        import dingtalk_bot  # noqa: WPS433
        _bot_mod = dingtalk_bot
    return _bot_mod


def load_cfg() -> dict:
    try:
        return json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("读取 config.json 失败：%s", exc)
        return {}


def render_confirm_page(ok: bool, message: str, action: str = "ack", cfg: dict | None = None) -> str:
    """确认结果页（手机 / PC 钉钉内置浏览器都好看）。"""
    color = "#16a34a" if ok else "#dc2626"
    icon = "✅" if ok else "⚠️"
    title = ("已确认无异常" if action != "undo" else "已撤销确认") if ok else "操作未生效"
    cfg = cfg or {}
    try:
        port = int((cfg.get("report") or {}).get("port", 8080))
    except Exception:
        port = 8080
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">
<link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png">
<link rel="icon" type="image/x-icon" href="/static/favicon.ico" sizes="any">
<title>{title}</title>
<style>
  body {{ margin:0; padding:0; font:16px/1.7 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
         background:#f5f6f8; color:#1f2329; }}
  .card {{ max-width:520px; margin:48px auto; background:#fff; border-radius:14px;
           box-shadow:0 2px 12px rgba(0,0,0,.08); overflow:hidden; }}
  .hd {{ padding:22px 24px; background:{color}; color:#fff; font-size:20px; font-weight:600; }}
  .bd {{ padding:20px 24px 26px; }}
  .msg {{ font-size:16px; word-break:break-all; white-space:pre-wrap; }}
  a.btn {{ display:inline-block; margin-top:20px; padding:10px 18px; border-radius:8px;
           background:#1677ff; color:#fff; text-decoration:none; font-size:15px; }}
  .tip {{ margin-top:16px; color:#8a8f99; font-size:13px; }}
</style></head>
<body><div class="card">
  <div class="hd">{icon} {title}</div>
  <div class="bd">
    <div class="msg">{message}</div>
    <a class="btn" href="/index.html">返回巡检报表</a>
    <div class="tip">本页由展厅大屏巡检程序提供 · 关闭即可</div>
  </div>
</div></body></html>"""


class Handler(SimpleHTTPRequestHandler):
    """静态只读服务 + /confirm 确认接口，禁用缓存，静默日志。"""

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        super().end_headers()

    def log_message(self, fmt, *args):
        log.debug("%s - %s", self.address_string(), fmt % args)

    # ---- 人工确认接口 -------------------------------------------------
    def handle_confirm(self, parsed) -> None:
        qs = urllib.parse.parse_qs(parsed.query)
        token = (qs.get("s") or [""])[0]
        action = (qs.get("a") or ["ack"])[0] or "ack"
        cfg = load_cfg()
        secret = str((cfg.get("alert") or {}).get("ack_secret", "") or "")
        # 用访问者请求里的 Host 反推基础地址（手机/PC 用哪个地址访问就用哪个）
        host = self.headers.get("Host") or ""
        base_url = f"http://{host}" if host else ""
        if not secret:
            ok, message = False, "服务端未配置 alert.ack_secret，无法校验按钮链接。请在 config.json 里补上。"
        else:
            try:
                ok, message, _detail = monitor_ack.apply_confirm(
                    token, secret, action, cfg, by="钉钉按钮", base_url=base_url)
            except Exception as exc:
                log.exception("处理确认请求异常")
                ok, message = False, f"处理失败：{exc}"
        log.info("确认接口 /confirm a=%s -> %s：%s", action, ok, message[:120])
        body = render_confirm_page(ok, message, action, cfg).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---- 供统一机器人转发的接口 ---------------------------------------
    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _apply_watch(self, cfg: dict, wraw: str):
        """平台下发「每块屏监控什么」，改本机 config.json 的 targets 配置。

        映射：change_alert / fullscreen_check -> targets[].detection；
              scroll_times -> targets[].scroll_check.times（空则移除）；
              alert_kinds -> targets[].alert_kinds（空列表 = 不限制）。
        巡检每轮重新加载 config.json，改完下一轮自动生效，无需重启。
        """
        try:
            data = json.loads(wraw)
        except Exception as exc:
            return self._json({"ok": False, "error": "watch 不是合法 JSON：%s" % exc}, 400)
        items = data.get("targets") if isinstance(data, dict) else None
        if not isinstance(items, dict) or not items:
            return self._json({"ok": False, "error": "watch 缺少 targets"}, 400)
        by_slug = {t.get("slug"): t for t in (cfg.get("targets") or []) if t.get("slug")}
        changed, unknown = [], []
        for slug, spec in items.items():
            t = by_slug.get(slug)
            if t is None:
                unknown.append(slug)
                continue
            if not isinstance(spec, dict):
                continue
            det = dict(t.get("detection") or {})
            if "change_alert" in spec:
                det["change_alert"] = bool(spec["change_alert"])
            if "fullscreen_check" in spec:
                det["fullscreen_check"] = bool(spec["fullscreen_check"])
            if det:
                t["detection"] = det
            else:
                t.pop("detection", None)
            if "scroll_times" in spec:
                times = [str(x) for x in (spec.get("scroll_times") or [])]
                if times:
                    sc = dict(t.get("scroll_check") or {})
                    sc["times"] = times
                    t["scroll_check"] = sc
                else:
                    t.pop("scroll_check", None)
            if "alert_kinds" in spec:
                ak = [str(x) for x in (spec.get("alert_kinds") or [])]
                if ak:
                    t["alert_kinds"] = ak
                else:
                    t.pop("alert_kinds", None)
            changed.append(slug)
        if not changed:
            return self._json({"ok": False,
                                "error": "没有匹配的目标（未知 slug：%s）" % (", ".join(unknown) or "-")}, 400)
        cfg_path = BASE_DIR / "config.json"
        try:
            tmp = cfg_path.with_name("config.json.tmp")
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(cfg_path)
        except Exception as exc:
            return self._json({"ok": False, "error": "写入 config.json 失败：%s" % exc}, 500)
        log.info("平台下发监控内容：更新 %d 个目标（%s），下一轮生效",
                 len(changed), ", ".join(changed))
        return self._json({"ok": True, "changed": changed, "unknown": unknown,
                           "detail": "已更新 %d 个目标的监控内容：%s（下一轮巡检生效）"
                                     % (len(changed), ", ".join(changed))})

    def handle_bot(self, parsed) -> None:
        """GET /bot/refresh|acks|unack?token=...

        只允许带正确 report.bot_token 的调用（由 IT统一运维平台的机器人发起）。
        """
        cfg = load_cfg()
        expect = str((cfg.get("report") or {}).get("bot_token", "") or "")
        qs = urllib.parse.parse_qs(parsed.query)
        token = (qs.get("token") or [""])[0]
        if not expect:
            return self._json({"ok": False, "error": "服务端未配置 report.bot_token"}, 503)
        if token != expect:
            log.warning("机器人接口 token 校验失败，来源 %s", self.address_string())
            return self._json({"ok": False, "error": "bad token"}, 401)

        path = parsed.path.rstrip("/")
        target = (qs.get("target") or [""])[0].strip()
        if path == "/bot/config":
            # 平台下发「每块屏监控什么」：watch=<json>，按 slug 改本机 config.json
            # 的 targets[].detection / alert_kinds / scroll_check。
            wraw = (qs.get("watch") or [""])[0].strip()
            if wraw:
                return self._apply_watch(cfg, wraw)
            raw = (qs.get("interval") or [""])[0].strip()
            try:
                val = int(raw)
            except (TypeError, ValueError):
                return self._json({"ok": False, "error": "interval 必须是整数"}, 400)
            if not 1 <= val <= 120:
                return self._json({"ok": False, "error": "interval 需在 1~120 分钟"}, 400)
            sched = cfg.setdefault("schedule", {})
            old = sched.get("interval_minutes")
            sched["interval_minutes"] = val
            cfg_path = BASE_DIR / "config.json"
            try:
                tmp = cfg_path.with_name("config.json.tmp")
                tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(cfg_path)
            except Exception as exc:
                return self._json({"ok": False, "error": "写入 config.json 失败：%s" % exc}, 500)
            log.info("平台下发展厅巡检间隔：%s -> %s 分钟（下一轮生效）", old, val)
            return self._json({"ok": True, "old": old, "new": val,
                               "detail": "采集机巡检间隔 %s → %s 分钟，下一轮生效" % (old, val)})
        try:
            bot = _bot()
            if path == "/bot/refresh":
                if not target:
                    return self._json({"ok": False, "error": "missing target"}, 400)
                text = bot.handle_refresh_command("刷新 " + target)
            elif path == "/bot/acks":
                text = bot.cmd_acks()
            elif path == "/bot/unack":
                if not target:
                    return self._json({"ok": False, "error": "missing target"}, 400)
                text = bot.handle_unack_command("取消确认 " + target)
            else:
                return self._json({"ok": False, "error": "unknown path"}, 404)
        except Exception as exc:
            log.exception("机器人接口处理异常")
            return self._json({"ok": False, "error": f"处理失败：{exc}"}, 500)
        log.info("机器人接口 %s target=%s -> ok", path, target or "-")
        return self._json({"ok": True, "text": text})

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path.rstrip("/")
        if p == "/confirm":
            return self.handle_confirm(parsed)
        if p in ("/bot/refresh", "/bot/acks", "/bot/unack"):
            return self.handle_bot(parsed)
        # 直接访问根路径时给首页
        if self.path in ("", "/"):
            self.path = "/index.html"
        return super().do_GET()


def serve(port: int = 8080, host: str = "203.0.113.0") -> None:
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    index = SHOTS_DIR / "index.html"
    if not index.exists():
        index.write_text(
            "<!DOCTYPE html><meta charset='utf-8'><title>展厅大屏巡检</title>"
            "<link rel='icon' type='image/svg+xml' href='/static/favicon.svg'>"
            "<link rel='icon' type='image/x-icon' href='/static/favicon.ico'>"
            "<body style='font:15px/1.6 sans-serif;padding:40px'>"
            "还没有巡检记录，等第一轮巡检跑完后再刷新。</body>",
            encoding="utf-8",
        )
    handler = functools.partial(Handler, directory=str(SHOTS_DIR))
    httpd = ThreadingHTTPServer((host, port), handler)
    log.info("报表服务已启动：http://%s:%d/  （根目录 %s）", host, port, SHOTS_DIR)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def load_port(default: int = 8080) -> int:
    cfg = load_cfg()
    try:
        return int((cfg.get("report") or {}).get("port", default))
    except Exception:
        return default


def main() -> int:
    parser = argparse.ArgumentParser(description="展厅大屏巡检报表网页服务")
    parser.add_argument("--port", type=int, default=load_port())
    parser.add_argument("--host", default="203.0.113.0")
    args = parser.parse_args()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(LOG_DIR / "report_server.log", encoding="utf-8"),
        ],
    )
    serve(port=args.port, host=args.host)
    return 0


if __name__ == "__main__":
    sys.exit(main())
