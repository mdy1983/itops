# -*- coding: utf-8 -*-
"""mon_portal.py —— IT 统一运维平台「运维平台跳转」。

集中管理各运维平台的连接信息与自动登录（免密跳转）。

已实测可自动登录的类型：
  * h3c_web    —— H3C 交换机/防火墙/无线控制器 Web（/wnm/frame/login.php）
                  防火墙走 AES flag 加密，交换机/AC 走明文 user_name/password
  * pve        —— Proxmox VE（POST /api2/json/access/ticket，root@pam）
  * generic    —— 只能打开首页（vSphere 老式客户端 / 需 MFA 的堡垒机）

不可自动登录的会明确标注「需手动登录」，不做伪装。
"""
from __future__ import annotations

import base64
import io
import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(BASE_DIR, "conf", "config.json")

_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

# ---------------------------------------------------------------- 配置
def _cfg():
    with io.open(CONF_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def platforms():
    """返回平台清单（含凭据）。配置在 conf/config.json → portal.platforms。"""
    try:
        lst = (_cfg().get("portal") or {}).get("platforms")
    except Exception:
        lst = None
    if not lst:
        lst = DEFAULT_PLATFORMS
    out = []
    for p in lst:
        d = dict(p)
        d.setdefault("id", "")
        d.setdefault("name", "")
        d.setdefault("account", "")
        d.setdefault("role", "")
        d.setdefault("url", "")
        d.setdefault("type", "generic")
        d.setdefault("password", "")
        d.setdefault("login_url", "")
        d.setdefault("enabled", 1)
        d.setdefault("note", "")
        out.append(d)
    return out


def platform_by_id(pid):
    for p in platforms():
        if p["id"] == pid:
            return p
    return None


# ---------------------------------------------------------------- HTTP 工具
def _req(url, data=None, headers=None, timeout=20, method=None):
    h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    if headers:
        h.update(headers)
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode()
        h.setdefault("Content-Type", "application/x-www-form-urlencoded")
    req = urllib.request.Request(url, data=body, headers=h,
                                 method=method or ("POST" if data is not None else "GET"))
    return urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX)


def _aes_flag(user, pwd):
    """H3C 防火墙 Web 登录的 flag：AES-CBC(长度补零的 用户名+密码)。

    与设备端 /web/frame/login.js 的 CryptoJS 实现一致：
      key = "1111111111111111" / iv = "2222222222222222" / Pkcs7
      每段先补 "0"+len(value)+value（len<10 时），否则 len(value)+value
    """
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    def _pl(v):
        return ("0%d%s" % (len(v), v)) if len(v) < 10 else ("%d%s" % (len(v), v))

    raw = (_pl(user) + _pl(pwd)).encode("utf-8")
    pad = 16 - (len(raw) % 16)
    raw += bytes([pad]) * pad
    enc = Cipher(algorithms.AES(b"1111111111111111"),
                 modes.CBC(b"2222222222222222")).encryptor()
    return base64.b64encode(enc.update(raw) + enc.finalize()).decode()


# ---------------------------------------------------------------- 自动登录
def _login_h3c(p):
    """H3C Web 自动登录：返回 (ok, 说明, 跳转 URL 或 None)。

    交换机/AC 用明文 user_name+password；防火墙用 AES flag。
    两者端点都是 /wnm/frame/login.php。
    """
    base = p["url"].rstrip("/")
    # 去掉末尾的 web/index.html 之类，取到设备根
    for suffix in ("/web/index.html", "/web/frame/login.html", "/web/frame/index.php"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    origin = base
    if not origin.startswith("http"):
        origin = "http://" + origin
    login_url = origin + "/wnm/frame/login.php"
    referer = origin + "/web/frame/login.html"

    if p.get("secure_login"):
        data = {"flag": _aes_flag(p["account"], p["password"]),
                "ssl": "true", "host": urllib.parse.urlparse(origin).hostname or "",
                "lang": "cn", "sec": "true", "pcLoginSec": "true"}
    else:
        data = {"user_name": p["account"], "password": p["password"],
                "ssl": "true", "host": urllib.parse.urlparse(origin).hostname or "",
                "lang": "cn"}

    try:
        r = _req(login_url, data=data, timeout=20,
                 headers={"X-Requested-With": "XMLHttpRequest", "Referer": referer})
        txt = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return False, "登录请求被拒绝（HTTP %s）" % e.code, None
    except Exception as e:                                    # noqa: BLE001
        return False, "登录失败：%s: %s" % (type(e).__name__, str(e)[:120]), None

    try:
        j = json.loads(txt)
    except Exception:
        return False, "返回内容无法解析：%s" % txt[:120], None
    if j.get("error"):
        return False, "登录被拒绝：%s" % (j.get("error") or j.get("msg") or "未知错误"), None
    url = j.get("url") or ""
    if not url:
        return False, "登录返回中无跳转地址", None
    if url.startswith("/"):
        url = origin + url
    return True, "登录成功", url


def _login_pve(p):
    """Proxmox VE 自动登录。

    实测结论（2026-11-12）：PVE 9.x 的 Web UI 用 ExtJS，
    登录是 POST /api2/json/access/ticket（username=root@pam + 明文密码）拿 ticket；
    之后浏览器只需带上 `PVEAuthCookie=<ticket>` 即可视为已登录
    （实测直接用该 header 请求 /api2/json/access/permissions 返回 200 + 权限列表）。
    传统的 POST /access/ticket 换 cookie 端点在这套版本上不存在（500）。
    """
    base = p["url"].rstrip("/")
    user = p["account"] or "root@pam"
    if "@" not in user:
        user = user + "@pam"
    data = {"username": user, "password": p["password"]}
    try:
        r = _req(base + "/api2/json/access/ticket", data=data, timeout=20)
        j = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        msg = "认证失败"
        try:
            msg = (json.loads(body).get("message") or msg).strip()
        except Exception:
            pass
        return False, "登录失败：%s（账号 %s）" % (msg, user), None
    except Exception as e:                                    # noqa: BLE001
        return False, "登录失败：%s: %s" % (type(e).__name__, str(e)[:120]), None

    d = j.get("data") or {}
    ticket = d.get("ticket") or ""
    cluster = d.get("clustername") or "-"
    if not ticket:
        return False, "未取得 ticket", None

    # 校验 ticket 确实有效
    try:
        rr = _req(base + "/api2/json/access/permissions", timeout=20,
                  headers={"Cookie": "PVEAuthCookie=%s" % ticket})
        jj = json.loads(rr.read().decode("utf-8", "replace"))
        if "data" not in jj:
            return False, "ticket 未生效", None
    except Exception as e:                                    # noqa: BLE001
        return False, "ticket 校验失败：%s" % str(e)[:100], None

    return True, "登录成功（集群 %s）" % cluster, {
        "url": base + "/",
        "cookie": "PVEAuthCookie=%s" % ticket,
    }


def auto_login(p):
    """执行自动登录。返回 (ok, 说明, 跳转信息)。

    跳转信息两种形态：
      * str  —— 直接跳转的 URL（H3C：sessionid 在 URL 里）
      * dict —— {"url": ..., "cookie": ..., "cookie_domain": ...}（PVE：需同源 cookie）
    """
    t = (p.get("type") or "generic").lower()
    try:
        if t == "h3c_web":
            return _login_h3c(p)
        if t == "pve":
            return _login_pve(p)
    except Exception as e:                                    # noqa: BLE001
        return False, "自动登录异常：%s: %s" % (type(e).__name__, str(e)[:150]), None
    # 不做自动登录：直接返回其密码登录页地址，由用户自行输入账号密码
    lu = (p.get("login_url") or p.get("url") or "").strip()
    if lu:
        return True, "跳转到密码登录页（需自行输入账号密码）", lu
    return False, "该平台未配置登录页地址，请手动打开", None


# ---------------------------------------------------------------- PVE 代理
def pve_proxy(pid, path, method="GET", body=None, headers=None, extra_cookie=None):
    """反向代理 PVE 页面并注入登录 Cookie。

    PVE 的 Web UI（ExtJS）必须同源带 PVEAuthCookie 才算已登录，
    而它运行在 192.0.2.x.x:8006，无法给第三方域设 cookie。
    因此由平台代为代理：浏览器访问 /portal/pve/<pid>/... 即处于登录态。

    返回 (status, content_type, body_bytes, extra_headers)
    """
    p = platform_by_id(pid)
    if not p or (p.get("type") or "") != "pve":
        return 404, "text/plain", b"not a pve platform", []
    base = p["url"].rstrip("/")
    user = p.get("account") or "root@pam"
    if "@" not in user:
        user = user + "@pam"

    # ① 优先复用浏览器带来的 PVEAuthCookie（上次代理登录下发）。
    #    原实现每个页面请求都重新 POST /access/ticket —— PVE 会话成倍膨胀。
    ticket = ""
    for piece in (extra_cookie or "").split(";"):
        piece = piece.strip()
        if piece.startswith("PVEAuthCookie="):
            ticket = piece.split("=", 1)[1]
            break

    def _new_ticket():
        """重新登录换 ticket。返回 (ticket, None) 或 (None, 错误 body)。"""
        try:
            j = json.loads(_req(base + "/api2/json/access/ticket", timeout=20,
                                data={"username": user,
                                      "password": p.get("password") or ""}).read().decode())
        except Exception as e:                                # noqa: BLE001
            return None, ("取 ticket 失败: %s" % str(e)[:200]).encode()
        d = j.get("data") or {}
        t = d.get("ticket") or ""
        if not t:
            return None, b"no ticket"
        return t, None

    if not ticket:
        ticket, err = _new_ticket()
        if err:
            return 502, "text/plain", err, []

    target = base + (path or "/")

    def _hdrs(t):
        hdrs = {
            "Cookie": "PVEAuthCookie=%s" % t,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Referer": base + "/",
            "Accept": "*/*",
        }
        if headers:
            for k, v in headers.items():
                if k.lower() not in ("host", "cookie", "content-length"):
                    hdrs[k] = v
        return hdrs

    def _fetch(t):
        req = urllib.request.Request(target, data=body, headers=_hdrs(t),
                                     method=method)
        r = urllib.request.urlopen(req, timeout=30, context=_SSL_CTX)
        data = r.read()
        ctype = r.headers.get("Content-Type", "application/octet-stream")
        extra = []
        sc = r.headers.get("Set-Cookie")
        if sc:
            extra.append(("Set-Cookie", _rewrite_pve_cookie(sc, base)))
        return r.status, ctype, data, extra

    try:
        return _fetch(ticket)
    except urllib.error.HTTPError as e:
        # 浏览器 ticket 过期（PVE ticket 2 小时）→ 换新 ticket 重试一次
        if e.code in (401, 403) and extra_cookie:
            ticket, err = _new_ticket()
            if err:
                return 502, "text/plain", err, []
            try:
                return _fetch(ticket)
            except urllib.error.HTTPError as e2:
                return e2.code, "text/plain", e2.read()[:4000], []
            except Exception as e2:                           # noqa: BLE001
                return 502, "text/plain", ("代理失败: %s" % str(e2)[:200]).encode(), []
        return e.code, "text/plain", e.read()[:4000], []
    except Exception as e:                                    # noqa: BLE001
        return 502, "text/plain", ("代理失败: %s" % str(e)[:200]).encode(), []


def _rewrite_pve_cookie(sc, base):
    """把 PVE 的 Set-Cookie 改写为可下发给浏览器的形式（同域代理用）。"""
    host = urllib.parse.urlparse(base).hostname or ""
    parts = []
    for piece in sc.split(","):
        piece = piece.strip()
        if not piece:
            continue
        kv = piece.split(";")[0]
        name = kv.split("=")[0]
        if name not in ("PVEAuthCookie", "CSRFPreventionToken"):
            continue
        parts.append("%s=; Path=/portal/pve" % name)
    return ", ".join(parts)


def probe(p):
    """探测平台可达性。返回 (ok, 说明)。"""
    u = p.get("url") or ""
    if not u:
        return False, "未配置访问链接"
    try:
        r = _req(u, timeout=12, method="GET")
        return True, "可访问（HTTP %s）" % r.status
    except urllib.error.HTTPError as e:
        return True, "可访问（HTTP %s）" % e.code
    except Exception as e:                                    # noqa: BLE001
        return False, "不可达：%s" % str(e)[:100]


# ---------------------------------------------------------------- 默认清单
# 说明：以下为占位默认值，实际以 conf/config.json → portal.platforms 为准
DEFAULT_PLATFORMS = (
    {"id": "fw", "name": "防火墙", "account": "admin", "role": "系统管理员",
     "password": "", "url": "https://198.51.100.1", "type": "h3c_web", "secure_login": True},
    {"id": "core_sw", "name": "核心交换机", "account": "admin", "role": "系统管理员",
     "password": "", "url": "https://198.51.100.2", "type": "h3c_web"},
    {"id": "wlc", "name": "无线控制器", "account": "admin", "role": "系统管理员",
     "password": "", "url": "https://192.0.2.251", "type": "h3c_web"},
    {"id": "pve1", "name": "PVE（ARM）", "account": "root@pam", "role": "系统管理员",
     "password": "", "url": "https://192.0.2.2:8006", "type": "pve"},
    {"id": "pve2", "name": "PVE（x86）", "account": "root@pam", "role": "系统管理员",
     "password": "", "url": "https://192.0.2.10:8006", "type": "pve"},
    {"id": "vsphere", "name": "vSphere Client", "account": "administrator@example.com",
     "role": "系统管理员", "password": "",
     "url": "https://192.0.2.249", "type": "generic",
     "login_url": "https://192.0.2.249/ui/"},
    {"id": "saas_jms", "name": "SAAS 堡垒机", "account": "peter", "role": "",
     "password": "", "url": "https://control.example.com/", "type": "generic",
     "login_url": "https://control.example.com/core/auth/login/",
     "note": "该堡垒机开启了 MFA 登录，需手动输入动态码"},
    {"id": "lan_jms", "name": "内网堡垒机", "account": "xiaojun", "role": "",
     "password": "", "url": "http://jms.space.com", "type": "generic",
     "login_url": "http://jms.space.com/core/auth/login/",
     "note": "该堡垒机开启了 MFA 登录，需手动输入动态码"},
)


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        p = platform_by_id(sys.argv[1])
        if not p:
            print("找不到平台", sys.argv[1])
            sys.exit(1)
        print(auto_login(p))
    else:
        for p in platforms():
            print("[%s] %-14s %-22s %s" % (p["id"], p["name"], p["url"], p["type"]))
