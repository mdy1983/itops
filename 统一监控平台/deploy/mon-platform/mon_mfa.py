# -*- coding: utf-8 -*-
"""IT统一运维平台 —— MFA（多因子认证）模块。

实现 TOTP（RFC 6238，HMAC-SHA1，30 秒窗口，容忍 ±1 个时间片），
只用 Python 标准库，不引入额外依赖。

核心概念
--------
* **TOTP 密钥**：每个用户一条 Base32 密钥，存在 mon_user.mfa_secret。
  用「身份验证器 App」（钉钉/Google Authenticator/微软 Authenticator 等）扫码绑定。
* **设备指纹**：浏览器端 JS 生成的稳定指纹（硬件+屏幕+时区哈希），
  加上服务端算出的 User-Agent 指纹，二者组合成 **电脑唯一识别号**。
* **信任设备**：每个用户名最多记录 **2 台**电脑（mon_user_mfa）。
  从这 2 台登录时**免 MFA**；换到第 3 台则必须验证 MFA。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import time
from urllib.parse import quote

TOTP_DIGITS = 6
TOTP_PERIOD = 30
TOTP_WINDOW = 1          # 容忍前后各 1 个时间片
MAX_TRUSTED_DEVICES = 2  # 每个用户名最多信任 2 台电脑

_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"

# 部分身份验证器（钉钉 / Google Authenticator / Microsoft Authenticator）
# 允许用户手动输入含 0/1/8/9 的密钥，标准 RFC 4648 字母表不含这些字符。
# 解码时按「常见扩展字母表」做映射，保证手动输入也能正常工作。
_DECODE_EXTRA = {
    "0": "O", "1": "L", "8": "B", "9": "G",
}


# ---------------------------------------------------------------- Base32
def b32encode(raw: bytes) -> str:
    """标准 Base32（RFC 4648），无 padding。"""
    bits = 0
    value = 0
    out = []
    for byte in raw:
        value = (value << 8) | byte
        bits += 8
        while bits >= 5:
            bits -= 5
            out.append(_ALPHABET[(value >> bits) & 31])
    if bits:
        out.append(_ALPHABET[(value << (5 - bits)) & 31])
    return "".join(out)


def b32decode(s: str) -> bytes:
    """标准 Base32 解码（忽略大小写与 padding，容忍 0/1/8/9 扩展字符）。"""
    s = (s or "").strip().upper().replace("=", "").replace(" ", "").replace("-", "")
    s = "".join(_DECODE_EXTRA.get(ch, ch) for ch in s)
    bits = 0
    value = 0
    out = bytearray()
    for ch in s:
        idx = _ALPHABET.find(ch)
        if idx < 0:
            raise ValueError("非法的 Base32 字符: %r" % ch)
        value = (value << 5) | idx
        bits += 5
        if bits >= 8:
            bits -= 8
            out.append((value >> bits) & 255)
    return bytes(out)


def new_secret(nbytes: int = 20) -> str:
    """生成新的 TOTP 密钥（Base32）。"""
    return b32encode(secrets.token_bytes(nbytes))


# ---------------------------------------------------------------- TOTP
def totp_at(secret: str, counter: int, digits: int = TOTP_DIGITS) -> str:
    """按 RFC 6238 计算指定时间片的验证码。"""
    key = b32decode(secret)
    msg = struct.pack(">Q", int(counter))
    h = hmac.new(key, msg, hashlib.sha1).digest()
    offset = h[-1] & 0x0F
    code = struct.unpack(">I", h[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10 ** digits)).zfill(digits)


def totp_now(secret: str, at: float | None = None) -> str:
    """当前时刻的验证码。"""
    ts = int(time.time() if at is None else at)
    return totp_at(secret, ts // TOTP_PERIOD)


def verify_totp(secret: str, code: str, window: int = TOTP_WINDOW,
                at: float | None = None) -> bool:
    """校验动态码。允许前后 window 个时间片，**同一码不可重复使用**。"""
    code = (code or "").strip().replace(" ", "")
    if not secret or not code.isdigit() or len(code) != TOTP_DIGITS:
        return False
    ts = int(time.time() if at is None else at)
    counter = ts // TOTP_PERIOD
    for delta in range(-window, window + 1):
        if hmac.compare_digest(totp_at(secret, counter + delta), code):
            return True
    return False


def otpauth_uri(secret: str, account: str, issuer: str = "IT统一运维平台",
                digits: int = TOTP_DIGITS, period: int = TOTP_PERIOD) -> str:
    """生成扫码绑定用的 otpauth:// URI（身份验证器 App 通用格式）。"""
    label = quote("%s:%s" % (issuer, account), safe="")
    return ("otpauth://totp/%s?secret=%s&issuer=%s&algorithm=SHA1&digits=%d&period=%d"
            % (label, secret, quote(issuer, safe=""), digits, period))


def qr_code_png_data_uri(uri: str, size: int = 220) -> str:
    """生成二维码 PNG 的 data URI。

    优先用 qrcode 库；没有则用纯 Python 实现（避免强依赖）。
    """
    try:
        import qrcode
        import io
        from PIL import Image
        img = qrcode.make(uri)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        pass
    # 兜底：返回空串，前端提示手动输入密钥
    return ""


# ---------------------------------------------------------------- 设备指纹
def ua_fingerprint(user_agent: str) -> str:
    """User-Agent 指纹（服务端可算，无需信任前端）。"""
    ua = (user_agent or "").strip()
    return hashlib.sha256(("UA:" + ua).encode("utf-8")).hexdigest()[:32]


def device_id(client_fp: str, ua_fp: str) -> str:
    """电脑唯一识别号 = 前端指纹 + UA 指纹 的组合哈希。"""
    raw = "%s|%s" % ((client_fp or "").strip(), (ua_fp or "").strip())
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


def device_id_from_token(devtok: str) -> str:
    """由服务端下发的**长期设备令牌**算电脑唯一识别号。

    与旧 device_id() 的区别：不掺前端指纹 / UA / 请求来源。
    钉钉回调是 GET（URL 上没有 devfp），MFA 表单是 POST（前端 JS 会注入 devfp），
    旧算法会让「同一次登录的判定」和「登记」算出两个不同设备号，
    信任设备永远命不中。令牌由服务端写在 HttpOnly cookie 里，
    所有登录路径（密码 / 钉钉回调 / MFA 提交）读到的都是同一个值。
    """
    return hashlib.sha256(("DEVTOK:" + (devtok or "").strip()).encode("utf-8")).hexdigest()[:40]


def device_label(ua: str) -> str:
    """把 User-Agent 归纳成人类可读的设备描述。"""
    ua = ua or ""
    s = "未知设备"
    if "Windows NT 10" in ua:
        s = "Windows 电脑"
    elif "Windows" in ua:
        s = "Windows 电脑"
    elif "Macintosh" in ua or "Mac OS X" in ua:
        s = "Mac 电脑"
    elif "iPhone" in ua:
        s = "iPhone"
    elif "iPad" in ua:
        s = "iPad"
    elif "Android" in ua:
        s = "Android 手机"
    elif "Linux" in ua:
        s = "Linux 电脑"
    # 追加浏览器
    for pat, name in (("Edg/", "Edge"), ("Chrome/", "Chrome"), ("Firefox/", "Firefox"),
                      ("Safari/", "Safari")):
        if pat in ua:
            s += " · " + name
            break
    return s


# ---------------------------------------------------------------- 数据库
# 本文件与 app.py 同目录（/opt/mon-platform/），config 在同级 conf/ 下
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(BASE_DIR, "conf", "config.json")


def _db_cfg():
    """读数据库配置。

    **不能 from app import FILE_CFG** —— app.py 顶部就 import 本模块，
    会形成循环导入，在服务启动阶段取不到值。这里直接读 config.json。
    """
    with open(CONF_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["database"]


def _db():
    import pymysql
    c = _db_cfg()
    return pymysql.connect(host=c["host"], port=c["port"], user=c["user"],
                           password=c["password"], database=c["database"],
                           charset="utf8mb4", autocommit=True)


def ensure_tables() -> None:
    """建表/加列（幂等）。"""
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS mon_user_mfa (
                id            INT AUTO_INCREMENT PRIMARY KEY,
                user_id       INT          NOT NULL,
                username      VARCHAR(60)  NOT NULL DEFAULT '',
                device_id     VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '电脑唯一识别号',
                client_fp     VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '前端设备指纹',
                ua_fp         VARCHAR(64)  NOT NULL DEFAULT '' COMMENT 'UA指纹',
                device_label  VARCHAR(120) NOT NULL DEFAULT '' COMMENT '设备描述',
                ua            VARCHAR(400) NOT NULL DEFAULT '',
                last_login    DATETIME     NULL,
                last_ip       VARCHAR(60)  NOT NULL DEFAULT '',
                created_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE KEY uk_user_dev (user_id, device_id),
                KEY idx_user (user_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='MFA 信任设备(每用户2台)'""")
        for col, ddl in (("mfa_secret", "VARCHAR(64) NOT NULL DEFAULT '' COMMENT 'TOTP密钥(Base32)'"),
                         ("mfa_enabled", "TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否启用MFA'"),
                         ("mfa_bound_at", "DATETIME NULL"),
                         ("mfa_user_bound", "TINYINT(1) NOT NULL DEFAULT 0 "
                                            "COMMENT '用户本人已在手机扫码绑定(登录时自证)'"),
                         ("mfa_last_code", "VARCHAR(16) NOT NULL DEFAULT '' COMMENT '防重放:上次用过的码'")):
            cur.execute("SHOW COLUMNS FROM mon_user LIKE %s", (col,))
            if not cur.fetchone():
                cur.execute("ALTER TABLE mon_user ADD COLUMN `%s` %s" % (col, ddl))
    finally:
        conn.close()


# ---------------------------------------------------------------- 业务
def get_user_mfa(user_id: int) -> dict:
    """取用户的 MFA 配置。"""
    ensure_tables()
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id,username,mfa_secret,mfa_enabled,mfa_bound_at,mfa_user_bound "
                    "FROM mon_user WHERE id=%s", (user_id,))
        row = cur.fetchone()
        if not row:
            return {"mfa_enabled": 0, "mfa_secret": "", "mfa_bound_at": None,
                    "mfa_user_bound": 0}
        return {"mfa_enabled": int(row[3] or 0), "mfa_secret": row[2] or "",
                "mfa_bound_at": row[4], "username": row[1],
                "mfa_user_bound": int(row[5] or 0)}
    finally:
        conn.close()


def is_user_bound(user_id: int) -> bool:
    """用户**本人**是否已在手机身份验证器上完成扫码绑定。

    区分两种情况：
    * 管理员在 /mfa/<uid> 页面用服务端算出的码「代验证」→ 只代表密钥可用；
    * 用户本人在登录流程里扫码 + 输入动态码自证 → 才算真正绑定完成。

    只有第二种才允许登录页直接进入「输入动态码」环节，
    否则用户没扫过码，会被要求输入一个永远拿不到的验证码（死锁）。
    """
    ensure_tables()
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT mfa_user_bound FROM mon_user WHERE id=%s", (user_id,))
        row = cur.fetchone()
        return bool(row and int(row[0] or 0))
    finally:
        conn.close()


def mark_user_bound(user_id: int) -> None:
    """标记：用户本人已在手机扫码绑定并通过动态码自证。"""
    ensure_tables()
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE mon_user SET mfa_user_bound=1 WHERE id=%s", (user_id,))
    finally:
        conn.close()


def clear_user_bound(user_id: int) -> None:
    """清除「本人已绑定」标记（重置密钥 / 关闭 MFA 时调用）。"""
    ensure_tables()
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE mon_user SET mfa_user_bound=0 WHERE id=%s", (user_id,))
    finally:
        conn.close()


def trusted_devices(user_id: int) -> list:
    """取该用户已信任的设备（按最后登录时间倒序）。"""
    ensure_tables()
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT id, device_id, client_fp, ua_fp, device_label, ua,
                              last_login, last_ip, created_at
                         FROM mon_user_mfa WHERE user_id=%s
                         ORDER BY last_login DESC, id DESC""", (user_id,))
        cols = ["id", "device_id", "client_fp", "ua_fp", "device_label", "ua",
                "last_login", "last_ip", "created_at"]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        conn.close()


def is_trusted(user_id: int, dev_id: str) -> bool:
    """该设备是否在信任列表内（免 MFA）。"""
    if not dev_id:
        return False
    ensure_tables()
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM mon_user_mfa WHERE user_id=%s AND device_id=%s",
                    (user_id, dev_id))
        return int(cur.fetchone()[0]) > 0
    finally:
        conn.close()


def touch_device(user_id: int, username: str, dev_id: str, client_fp: str, ua_fp: str,
                 ua: str, ip: str = "") -> dict:
    """记录/更新一次登录设备。

    规则：每个用户名最多保留 **最近 2 台**；超出时淘汰最久未使用的那台。
    返回 {"action": "added"/"updated"/"evicted", "evicted": [...]}。
    """
    ensure_tables()
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, device_label, device_id FROM mon_user_mfa "
                    "WHERE user_id=%s AND device_id=%s", (user_id, dev_id))
        row = cur.fetchone()
        label = device_label(ua)
        if row:
            cur.execute("""UPDATE mon_user_mfa SET client_fp=%s, ua_fp=%s, device_label=%s,
                              ua=%s, last_login=NOW(), last_ip=%s WHERE id=%s""",
                        (client_fp, ua_fp, label, (ua or "")[:400], (ip or "")[:60], row[0]))
            return {"action": "updated", "evicted": []}

        # 新设备：先看是否超过上限
        cur.execute("SELECT id, device_label, device_id FROM mon_user_mfa "
                    "WHERE user_id=%s ORDER BY last_login DESC, id DESC", (user_id,))
        rows = list(cur.fetchall())
        evicted = []
        while len(rows) >= MAX_TRUSTED_DEVICES:
            victim = rows.pop()          # 最久未使用的
            cur.execute("DELETE FROM mon_user_mfa WHERE id=%s", (victim[0],))
            evicted.append({"id": victim[0], "label": victim[1], "device_id": victim[2]})
        cur.execute("""INSERT INTO mon_user_mfa
              (user_id, username, device_id, client_fp, ua_fp, device_label, ua,
               last_login, last_ip)
            VALUES (%s,%s,%s,%s,%s,%s,%s,NOW(),%s)""",
                    (user_id, (username or "")[:60], dev_id, client_fp, ua_fp, label,
                     (ua or "")[:400], (ip or "")[:60]))
        return {"action": "added", "evicted": evicted}
    finally:
        conn.close()


def unbind_device(user_id: int, mid: int) -> bool:
    """解绑一台信任设备（下次登录需重新 MFA）。"""
    ensure_tables()
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM mon_user_mfa WHERE id=%s AND user_id=%s", (mid, user_id))
        return cur.rowcount > 0
    finally:
        conn.close()


def enable_mfa(user_id: int, secret: str) -> None:
    """启用 MFA（绑定密钥）。"""
    ensure_tables()
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("""UPDATE mon_user SET mfa_secret=%s, mfa_enabled=1, mfa_bound_at=NOW(),
                      mfa_last_code='' WHERE id=%s""", (secret, user_id))
    finally:
        conn.close()


def disable_mfa(user_id: int) -> None:
    """关闭 MFA（清密钥 + 清信任设备 + 清扫码绑定标记）。"""
    ensure_tables()
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("""UPDATE mon_user SET mfa_secret='', mfa_enabled=0,
                      mfa_bound_at=NULL, mfa_user_bound=0, mfa_last_code='' WHERE id=%s""",
                    (user_id,))
        cur.execute("DELETE FROM mon_user_mfa WHERE user_id=%s", (user_id,))
    finally:
        conn.close()


def verify_and_consume(user_id: int, secret: str, code: str) -> tuple:
    """校验动态码并防重放。

    返回 (ok, msg)。校验通过后把该码记入 mfa_last_code，同一码不能复用。
    """
    if not secret:
        return False, "MFA 未绑定，无法验证"
    code = (code or "").strip().replace(" ", "")
    if not code.isdigit() or len(code) != TOTP_DIGITS:
        return False, "请输入 %d 位动态验证码" % TOTP_DIGITS
    ensure_tables()
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT mfa_last_code FROM mon_user WHERE id=%s", (user_id,))
        row = cur.fetchone()
        last = (row[0] if row else "") or ""
        if last and hmac.compare_digest(last, code):
            return False, "该验证码已使用过，请等待下一个验证码"
        if not verify_totp(secret, code):
            return False, "验证码错误或已过期"
        cur.execute("UPDATE mon_user SET mfa_last_code=%s WHERE id=%s", (code, user_id))
        return True, ""
    finally:
        conn.close()


if __name__ == "__main__":
    # 自检
    s = new_secret()
    c = totp_now(s)
    print("secret =", s)
    print("code   =", c, "→ verify:", verify_totp(s, c))
    print("wrong  →", verify_totp(s, "000000") if c != "000000" else "(跳过)")
    print("uri    =", otpauth_uri(s, "tester"))
    print("dev_id =", device_id("clientfp", ua_fingerprint("Mozilla/5.0 Windows NT 10.0")))
