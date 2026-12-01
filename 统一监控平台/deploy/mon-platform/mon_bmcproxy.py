# -*- coding: utf-8 -*-
"""mon_bmcproxy.py —— BMC 管理口反向代理（同源免密访问）。

背景：BMC(iDRAC/iLO/iBMC) Web UI 需在其自身域名下认证，无法从平台域名给 BMC 域设
cookie。因此由平台代为代理：浏览器访问 `/bmc/<device_id>/...`，后端带凭据请求 BMC，
用户无需再输账号密码，地址栏仍是平台域名（同源）。

认证策略（实测 12 台 BMC，2026-11-29）：
  ① **Basic Auth**（默认，9/12 台有效）：每个请求带 Authorization: Basic，
     无会话数限制、无状态、最稳。iDRAC9 / iLO / 华为 iBMC 都支持。
  ② iDRAC `/data/login`（新版 iDRAC 9 的部分机器，如 192.0.2.210）：
     Basic Auth 不生效时回退，POST /data/login 拿 cookie + forwardUrl(ST1/ST2)。
     会话缓存 25 分钟复用（iDRAC 在线会话数有限，默认最多 5~6 个）。

路径处理：BMC 页面里的相对路径（js/...、images/...）在代理路径下自然解析；
少数绝对路径（/js/、/css/ 等）重写为 /bmc/<id>/ 前缀。
凭据来源：/opt/h3c-monitor/conf/bmc.json 的 hosts[]。
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BMC_CONF = "/opt/h3c-monitor/conf/bmc.json"

_SESSION_TTL = 1500          # 25 分钟重登一次（iDRAC Web 会话通常 30 分钟超时）
_sessions = {}               # device_id -> {"session":..., "ip":..., "fwd":..., "ts":...}
_home_cache = {}             # device_id -> 正确的首页路径（iDRAC8=/index.html, iDRAC9=/restgui/index.html, iLO/iBMC=/）
_lock = threading.Lock()

# 首页候选（不同厂商/固件版本的 Web UI 入口不同）
HOME_CANDIDATES = ("restgui/index.html", "index.html", "")


def _bmc_conf():
    try:
        with io.open(BMC_CONF, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def find_host(ip=None):
    """从 bmc.json 找主机凭据（按 ip 精确匹配）。"""
    hosts = (_bmc_conf().get("hosts") or [])
    if ip:
        for h in hosts:
            if str(h.get("ip") or h.get("host") or "") == str(ip):
                return h
    return None


def _basic_header(user, pwd):
    tok = base64.b64encode(("%s:%s" % (user or "", pwd or "")).encode()).decode()
    return "Basic " + tok


def _try_basic(ip, user, pwd, path, method, body, headers):
    """用 Basic Auth 直接请求 BMC。返回 (status, ctype, data, extra) 或 None 表示不可用。"""
    import requests
    import urllib3
    urllib3.disable_warnings()
    h = dict(headers or {})
    h["Authorization"] = _basic_header(user, pwd)
    target = "https://%s/%s" % (ip, (path or "").lstrip("/"))
    try:
        r = requests.request(method, target, data=body, headers=h,
                             verify=False, timeout=25, allow_redirects=False)
    except Exception:
        return None
    # 跳登录页 = Basic Auth 对该机无效
    loc = (r.headers.get("Location") or "").lower()
    if "login" in loc or "start.html" in loc:
        return None
    ctype = r.headers.get("Content-Type") or "application/octet-stream"
    return r.status_code, ctype, r.content, dict(r.headers), target


def _idrac_login(ip, user, pwd):
    """iDRAC /data/login 认证。返回 (session, forwardUrl) 或 (None, 错误)。"""
    import requests
    import urllib3
    urllib3.disable_warnings()
    s = requests.Session()
    s.verify = False
    try:
        r = s.post("https://%s/data/login" % ip,
                   data={"user": user, "password": pwd},
                   timeout=30, allow_redirects=False)
        m = re.search(r"<forwardUrl>([^<]+)</forwardUrl>", r.text)
        ar = re.search(r"<authResult>(\d+)</authResult>", r.text)
        err = re.search(r"<errorMsg>([^<]+)</errorMsg>", r.text)
        if ar and ar.group(1) != "0":
            msg = err.group(1) if err else r.text[:120]
            return None, "iDRAC 登录未成功（authResult=%s）：%s" % (ar.group(1), msg)
        if not m or "<status>ok</status>" not in r.text:
            return None, "iDRAC 登录失败：%s" % r.text[:150]
        return s, m.group(1)
    except Exception as e:                            # noqa: BLE001
        return None, "iDRAC 登录异常：%s: %s" % (type(e).__name__, str(e)[:150])


def _get_idrac_session(device_id, ip, user, pwd):
    now = time.time()
    with _lock:
        c = _sessions.get(device_id)
        if (c and c.get("ip") == ip and c.get("user") == user
                and now - c.get("ts", 0) < _SESSION_TTL):
            return c["session"], c.get("fwd", ""), None
    # 重登前先登出旧会话，避免 iDRAC 在线会话数被占满（默认最多 5~6 个）
    with _lock:
        old = _sessions.pop(device_id, None)
    if old and old.get("session"):
        try:
            old["session"].post("https://%s/data/logout" % ip, timeout=6)
        except Exception:
            pass
    s, fwd = _idrac_login(ip, user, pwd)
    if s is None:
        return None, "", fwd
    with _lock:
        _sessions[device_id] = {"session": s, "ip": ip, "user": user,
                                "fwd": fwd, "ts": now}
    return s, fwd, None


def probe_home(device_id, ip, user, pwd):
    """探测该 BMC 的 Web UI 首页路径（缓存）。返回首页路径字符串。

    注意：iDRAC8 走 /data/login（Basic 无效），不能靠 Basic 探测浪费；
    若已有 iDRAC session 缓存（含 forwardUrl），直接从中取路径。
    """
    with _lock:
        cached = _home_cache.get(device_id)
        if cached is not None:
            return cached
        s = _sessions.get(device_id)
        if s and s.get("fwd"):
            # forwardUrl 形如 "index.html?ST1=...,ST2=..."
            path = s["fwd"].split("?")[0]
            _home_cache[device_id] = path
            return path
    chosen = "index.html"
    for cand in HOME_CANDIDATES:
        r = _try_basic(ip, user, pwd, cand, "GET", None, {})
        if r and r[0] == 200 and b"login" not in r[2][:2000].lower():
            chosen = cand
            break
    with _lock:
        _home_cache[device_id] = chosen
    return chosen


def _rewrite(txt, base, ctype):
    """重写 BMC 页面里的绝对路径为代理前缀。

    iDRAC9 的 Angular 页面大量使用根路径 API（/redfish/、/sysmgmt/ 等），
    若不让它们走代理，浏览器会打到平台域名 404，Angular 起不来。
    """
    for pat in ("/js/", "/css/", "/images/", "/data?", "/data/", "/start.html",
                "/index.html", "/login.html", "/restgui/", "/redfish/",
                "/sysmgmt/", "/locale/", "/views/", "/templates/",
                "/wsman/", "/cgi-bin/", "/plugin/", "/help/"):
        txt = txt.replace('"' + pat, '"' + base + pat).replace("'" + pat, "'" + base + pat)
    return txt


def _inject_autofill(txt, user, pwd):
    """在 BMC 登录页 HTML 里注入脚本：自动填账号密码并提交登录。

    兼容两类登录页：
      · iDRAC9（Angular）：ng-model config.username/password + onButtonAction('login')
      · iDRAC8（老版）：input[name=user/password] + frmSubmit()/sendLoginRequest()
    只在检测到登录表单时注入；登录页资源没加载好时脚本会轮询重试。
    """
    low = txt.lower()
    is_login = ("name=\"username\"" in low or "name='username'" in low or
                "name=\"user\"" in low or "name='user'" in low or
                "ng-model=\"config.username\"" in low or "login" in low[:1500])
    if not is_login:
        return txt
    js = """
<script>
(function(){
  var U = %s, P = %s, n = 0;
  function fillDoc(doc, submit8){
    if (!doc) return false;
    // iDRAC9 Angular：只预填账号密码，不自动提交（其 session API 在代理下会 401，
    // 交给用户点 Log In，至少省去手输账号密码）
    var iu = doc.querySelector('input[name="username"]');
    if (iu && doc.defaultView && doc.defaultView.angular) {
      var sc = doc.defaultView.angular.element(iu).scope();
      if (sc && sc.config){
        sc.config.username = U; sc.config.password = P;
        if (sc.$apply) sc.$apply();
        return true;
      }
    }
    // iDRAC8 老版 / HPE iframe：预填（id 或 name）
    var u8 = doc.querySelector('input[name="user"], input#user, input#username, input[name="username"]');
    var p8 = doc.querySelector('input[name="password"], input#password');
    var ph = doc.querySelector('input[name="password_hidden"]');
    if (u8 && p8){
      u8.value = U; p8.value = P; if (ph) ph.value = P;
      // 触发 Angular/事件监听（HPE/iDRAC 部分页面需要）
      try { u8.dispatchEvent(new Event('input',{bubbles:true}));
            p8.dispatchEvent(new Event('input',{bubbles:true})); } catch(e){}
      if (submit8 && doc.defaultView && typeof doc.defaultView.frmSubmit === 'function')
        doc.defaultView.frmSubmit();
      return true;
    }
    return false;
  }
  function fill(){
    if (fillDoc(document, true)) return true;
    // HPE iLO / iDRAC8：登录表单在 iframe 里（同源代理可访问）
    var frames = document.querySelectorAll('iframe');
    for (var i=0;i<frames.length;i++){
      try { if (fillDoc(frames[i].contentDocument, false)) return true; } catch(e){}
    }
    return false;
  }
  var t = setInterval(function(){ if (fill() || ++n > 60) clearInterval(t); }, 300);
})();
</script>
""" % (json.dumps(user), json.dumps(pwd))
    # 插到 </body> 前（没有则追加末尾）
    idx = txt.lower().rfind("</body>")
    if idx >= 0:
        return txt[:idx] + js + txt[idx:]
    return txt + js


def proxy(device_id, ip, user, pwd, path, method="GET", body=None, headers=None):
    """代理请求。返回 (status, content_type, body_bytes, extra_headers)。"""
    base = "/bmc/%s" % device_id

    # 首页：先探测该 BMC 正确的 Web UI 入口（iDRAC8=/index.html, iDRAC9=/restgui/index.html, iLO=/）
    if method == "GET" and (not path or path in ("index.html", "/", "start.html", "restgui/")):
        home = probe_home(device_id, ip, user, pwd)
        # ⚠ 首页若在子目录（如 restgui/index.html），必须让浏览器地址也带该目录，
        #   否则页面里的相对路径（css/x.css）会基于 /bmc/<id>/ 解析 → 404，Angular 起不来。
        if "/" in home:
            return 302, "text/plain", b"redirect", [("Location", base + "/" + home)]
        path = home

    # ① 优先 Basic Auth（无状态，覆盖大多数 BMC）
    r = _try_basic(ip, user, pwd, path, method, body, headers)
    if r is not None:
        st, ctype, data, rh, target = r
        extra = []
        for k in ("Location", "Refresh"):
            v = rh.get(k)
            if v:
                if "login" in v.lower() or "start.html" in v.lower():
                    v = base + "/"
                elif v.startswith("http://") or v.startswith("https://"):
                    v = base + "/" + v.split("/", 3)[-1]
                elif v.startswith("/"):
                    v = base + v
                extra.append((k, v))
        ct_l = ctype.lower()
        if ct_l.startswith("text/html"):
            txt = _rewrite(data.decode("utf-8", "replace"), base, ctype)
            txt = _inject_autofill(txt, user, pwd)
            data = txt.encode("utf-8")
        elif ct_l.startswith("text/javascript") or ct_l.startswith("application/javascript"):
            data = _rewrite(data.decode("utf-8", "replace"), base, ctype).encode("utf-8")
        extra.append(("Cache-Control", "no-store"))
        return st, ctype, data, extra

    # ② Basic Auth 无效 → iDRAC /data/login（带 session）
    s, fwd, err = _get_idrac_session(device_id, ip, user, pwd)
    if s is None:
        return 502, "text/plain; charset=utf-8", (err or "BMC 登录失败").encode("utf-8"), []
    # 首页用 forwardUrl（含 ST1/ST2），其它路径照常
    real_path = fwd if (path in ("", "index.html", "/")) else path
    target = "https://%s/%s" % (ip, real_path.lstrip("/"))
    fwd_headers = {k: v for k, v in (headers or {}).items()
                   if k.lower() in ("content-type", "accept", "x-requested-with")}
    try:
        resp = s.request(method, target, data=body, headers=fwd_headers,
                         timeout=25, allow_redirects=False)
    except Exception as e:                            # noqa: BLE001
        with _lock:
            _sessions.pop(device_id, None)
        return 502, "text/plain; charset=utf-8", (
            "BMC 请求失败：%s: %s" % (type(e).__name__, str(e)[:150])).encode("utf-8"), []
    ctype = resp.headers.get("Content-Type") or "application/octet-stream"
    extra = []
    for k in ("Location", "Refresh"):
        v = resp.headers.get(k)
        if v:
            if "login" in v.lower() or "start.html" in v.lower():
                v = base + "/"
            elif v.startswith("http://") or v.startswith("https://"):
                v = base + "/" + v.split("/", 3)[-1]
            elif v.startswith("/"):
                v = base + v
            extra.append((k, v))
    data = resp.content
    ct_l = ctype.lower()
    if ct_l.startswith("text/html"):
        txt = _rewrite(data.decode("utf-8", "replace"), base, ctype)
        txt = _inject_autofill(txt, user, pwd)
        data = txt.encode("utf-8")
    elif ct_l.startswith("text/javascript") or ct_l.startswith("application/javascript"):
        data = _rewrite(data.decode("utf-8", "replace"), base, ctype).encode("utf-8")
    extra.append(("Cache-Control", "no-store"))
    return resp.status_code, ctype, data, extra


def invalidate(device_id):
    with _lock:
        _sessions.pop(device_id, None)
