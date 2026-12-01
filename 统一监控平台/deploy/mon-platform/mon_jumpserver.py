# -*- coding: utf-8 -*-
"""mon_jumpserver.py —— JumpServer 堡垒机用户权限管理（离职注销用）。

API（JumpServer 3.x，实测 control.example.com）：
  认证：POST /api/v1/authentication/auth/           {username,password}
        → 200 且无 error  = 直接拿到 token（未开 MFA）
        → 200 且 error=mfa_required = 需调 challenge
   MFA：POST /api/v1/authentication/mfa/challenge/  {code, type:"otp"}
        （type 必须是 "otp"，否则报「该 MFA () 方式没有启用」）
  用户：GET  /api/v1/users/users/?search=<name>     查用户
        POST /api/v1/users/users/<id>/remove/       删除用户（级联清权限）
        （JumpServer 删除用户是 POST remove，不是 DELETE）

设计原则（与 mon_vpn / mon_oa 一致）：
  · 只用标准库 urllib，无第三方依赖
  · 凭据放 conf/config.json → jumpserver 段（不硬编码）
  · MFA Secret 可选；如配置则自动生成 TOTP，否则返回 mfa_required 让上层标待人工
  · 按「姓名」匹配用户（申请人姓名锚点），精确优先、其次包含；绝不误删 admin
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import struct
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(BASE_DIR, "conf", "config.json")


def _cfg():
    try:
        with io.open(CONF_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def js_cfg():
    c = (_cfg().get("jumpserver") or {})
    return {
        "base_url": (c.get("base_url") or "https://control.example.com").rstrip("/"),
        "username": c.get("username") or "",
        "password": c.get("password") or "",
        "mfa_secret": c.get("mfa_secret") or "",
        "timeout": int(c.get("timeout") or 20),
        "verify_ssl": bool(c.get("verify_ssl", False)),   # 内网自签证书，默认不校
        "enabled": bool(c.get("enabled", True)),
    }


def totp(secret: str, step: int = 0) -> str:
    """标准 RFC6238 TOTP（SHA1 / 6 位 / 30 秒）。"""
    key = base64.b32decode(secret + "=" * ((8 - len(secret) % 8) % 8))
    msg = struct.pack(">Q", int(time.time() // 30) + step)
    h = hmac.new(key, msg, hashlib.sha1).digest()
    off = h[-1] & 0x0F
    return "%06d" % ((struct.unpack(">I", h[off:off + 4])[0] & 0x7FFFFFFF) % 1000000)


class JumpServerClient:
    """轻量 API 客户端：用 urllib + cookiejar 维持会话。"""

    def __init__(self, cfg=None):
        self.cfg = cfg or js_cfg()
        self.base = self.cfg["base_url"]
        self.timeout = self.cfg["timeout"]
        self.token = ""
        self.cookies = {}
        if not self.cfg["verify_ssl"]:
            import ssl
            self.ssl_ctx = ssl._create_unverified_context()
        else:
            self.ssl_ctx = None

    def _cookie_header(self):
        return "; ".join("%s=%s" % (k, v) for k, v in self.cookies.items())

    def _req(self, path, body=None, method=None):
        """返回 (status, dict/text)。自动带 cookie、收集 Set-Cookie。"""
        url = self.base + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method or ("POST" if body is not None else "GET"))
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.cookies:
            req.add_header("Cookie", self._cookie_header())
        try:
            r = urllib.request.urlopen(req, timeout=self.timeout, context=self.ssl_ctx)
            status = r.status
            raw = r.read().decode("utf-8", "replace")
            sc = r.headers.get("Set-Cookie") or ""
        except urllib.error.HTTPError as e:
            status = e.code
            raw = e.read().decode("utf-8", "replace")
            sc = e.headers.get("Set-Cookie") or ""
        except Exception as e:                            # noqa: BLE001
            return 0, {"error": "%s: %s" % (type(e).__name__, str(e)[:200])}
        # 收集 cookie（只取 name=value）
        for part in sc.split(","):
            seg = part.strip().split(";")[0]
            if "=" in seg and not seg.lower().startswith("expires"):
                k, _, v = seg.partition("=")
                self.cookies[k.strip()] = v.strip()
        try:
            return status, json.loads(raw)
        except Exception:
            return status, raw[:2000]

    # ---- 认证 ---------------------------------------------------------
    def auth(self):
        """认证。返回 (ok, msg)。MFA 开启且配了 secret 时自动完成 challenge。"""
        if not self.cfg["username"] or not self.cfg["password"]:
            return False, "jumpserver 凭据未配置（conf/config.json → jumpserver）"
        st, r = self._req("/api/v1/authentication/auth/",
                          {"username": self.cfg["username"], "password": self.cfg["password"]})
        if not isinstance(r, dict):
            return False, "认证返回异常：%s" % str(r)[:200]
        if r.get("error") == "mfa_required" or (isinstance(r.get("data"), dict)
                                                 and r["data"].get("choices")):
            secret = self.cfg["mfa_secret"]
            if not secret:
                return False, "需要 MFA 验证码，但未配置 jumpserver.mfa_secret（请管理员禁用 MFA 或提供 Secret）"
            # 逐个时间窗尝试，最多 3 次（避免触发 30 分钟锁定）
            for step in (0, -1, 1):
                st2, r2 = self._req("/api/v1/authentication/mfa/challenge/",
                                    {"code": totp(secret, step), "type": "otp"})
                if isinstance(r2, dict) and not r2.get("error"):
                    self.token = str(r2.get("token") or r2.get("access") or "")
                    return True, "MFA 认证成功（窗口 step=%+d）" % step
                if isinstance(r2, dict) and "锁定" in str(r2.get("msg") or ""):
                    return False, "MFA 错误次数过多，账号被临时锁定"
            return False, "MFA 验证码错误（已尝试 3 个时间窗，请核对 jumpserver.mfa_secret / 服务器时间）"
        if r.get("error"):
            return False, "认证失败：%s %s" % (r.get("error"), r.get("msg") or "")
        self.token = str(r.get("token") or r.get("access") or "")
        return True, "认证成功"

    def _auth_header(self):
        return {"Authorization": "Bearer %s" % self.token} if self.token else {}

    # ---- 用户管理 -----------------------------------------------------
    def find_by_name(self, name: str):
        """按姓名查 JumpServer 用户，返回匹配列表。"""
        name = (name or "").strip()
        if not name:
            return []
        ok, msg = self.auth()
        if not ok:
            raise RuntimeError(msg)
        # 全局用户列表；search 参数在 JumpServer 3.x 支持
        st, r = self._req("/api/v1/users/users/?search=%s&limit=100" %
                          urllib.parse.quote(name))
        if not isinstance(r, dict):
            # 用 cookie 再试（API 也接受 session）
            st, r = self._req("/api/v1/users/users/?limit=500")
        rows = r if isinstance(r, list) else (r.get("results") or r.get("data") or [])
        exact, partial = [], []
        for u in rows:
            if not isinstance(u, dict):
                continue
            un, nm = str(u.get("username") or ""), str(u.get("name") or "")
            if nm == name or un == name:
                exact.append(u)
            elif name in nm or name in un:
                partial.append(u)
        return exact or partial

    def remove_user(self, user_id, username=""):
        """删除用户（级联清理其所有授权）。返回 (ok, detail)。"""
        if str(username).lower() in ("admin", "administrator", "root"):
            return False, "拒绝删除内置管理员账号 %s" % username
        ok, msg = self.auth()
        if not ok:
            return False, msg
        st, r = self._req("/api/v1/users/users/%s/remove/" % user_id, {})
        if st in (200, 204) or (isinstance(r, dict) and not r.get("error")):
            return True, "已删除 JumpServer 用户 %s（id=%s）" % (username or "?", user_id)
        if st == 404:
            return True, "JumpServer 用户 %s 不存在（无需删除）" % (username or user_id)
        return False, "删除失败 HTTP %s：%s" % (st, str(r)[:300])


# ---- 给 mon_oa 动作链用的高层函数 ------------------------------------
def revoke_user_by_name(name: str):
    """按姓名删除堡垒机用户权限。返回 (status, detail)。

    status: success / failed / notfound / skipped
    """
    cfg = js_cfg()
    if not cfg["enabled"]:
        return "skipped", "堡垒机注销未启用（jumpserver.enabled=false）"
    if not name:
        return "notfound", "未取到申请人姓名，未操作堡垒机"
    try:
        c = JumpServerClient(cfg)
        users = c.find_by_name(name)
    except Exception as e:                                # noqa: BLE001
        return "failed", "查询堡垒机用户失败：%s: %s" % (type(e).__name__, str(e)[:200])
    if not users:
        return "notfound", "堡垒机中未找到「%s」的用户，无需删除" % name
    details, ok_all = [], True
    for u in users:
        uid = u.get("id")
        un = str(u.get("username") or "")
        ok, det = c.remove_user(uid, un)
        details.append("%s %s：%s" % ("✅" if ok else "❌", un, det))
        if not ok:
            ok_all = False
    return ("success" if ok_all else "failed"), "\n".join(details)[:4000]


if __name__ == "__main__":
    import sys
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    print(revoke_user_by_name(name))
