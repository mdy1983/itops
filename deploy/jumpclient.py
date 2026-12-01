# -*- coding: utf-8 -*-
"""JumpServer 客户端：MFA 绑定/登录 + API 调用（复用登录态）。

关键：账号 itops 首次登录会强制走 MFA 绑定流程，绑定页会显示 Secret，
本模块用标准 TOTP 算法本地生成验证码完成绑定，之后用登录态调 API。

用法（脚本方式）：
    from jumpclient import JumpClient
    c = JumpClient()
    c.login()
    data = c.api_get("/api/v1/users/users/")
"""
from __future__ import annotations
import os, json, base64, hmac, hashlib, struct, time, urllib.parse
for _k in ("http_proxy","https_proxy","all_proxy","HTTP_PROXY","HTTPS_PROXY","ALL_PROXY"):
    os.environ.pop(_k, None)
os.environ["NO_PROXY"] = "*"

from playwright.sync_api import sync_playwright

BASE = "https://control.example.com"
UI = BASE + "/ui/#/"
USER = "itops"
PWD = "YOUR_JUMPSERVER_PASSWORD"
# MFA Secret：从绑定页提取（otpauth://totp/...?secret=WI4CY3CKU7RR5EVX）
MFA_SECRET = "WI4CY3CKU7RR5EVX"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_js_state.json")
# 绑定成功那一刻的 Secret 必须落盘保存：绑定页每次刷新都会生成新 Secret，
# 用错的 Secret 去验证会触发账号锁定（JumpServer 5 次错误即锁 30 分钟）。
SECRET_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_js_mfa_secret.json")


def totp(secret: str, step: int = 0) -> str:
    key = base64.b32decode(secret + "=" * ((8 - len(secret) % 8) % 8))
    msg = struct.pack(">Q", int(time.time() // 30) + step)
    h = hmac.new(key, msg, hashlib.sha1).digest()
    off = h[-1] & 0x0F
    return "%06d" % ((struct.unpack(">I", h[off:off+4])[0] & 0x7FFFFFFF) % 1000000)


class JumpClient:
    def __init__(self, headless=True):
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.launch(headless=headless, args=["--no-sandbox"])
        self.ctx = self.browser.new_context(ignore_https_errors=True,
                                            viewport={"width": 1440, "height": 900})
        self.page = self.ctx.new_page()
        self.logged_in = False

    def close(self):
        try: self.browser.close()
        finally: self.pw.stop()

    def _secret_on_page(self):
        """从当前绑定页读取 Secret（每次访问 bind 页都会重新生成）。"""
        import re
        txt = self.page.locator("body").inner_text()
        m = re.search(r"Secret:\s*(\S+)", txt)
        if not m:
            # 兜底：找 16 位纯 Base32 文本节点
            m = re.search(r"\b([A-Z2-7]{16})\b", txt)
        return m.group(1) if m else ""

    def login(self, max_wait=60):
        """登录（含首次 MFA 绑定）。成功后 self.logged_in=True。

        注意：JumpServer 首次登录强制绑定 MFA，且绑定页每次访问都生成新 Secret，
        必须在**同一次页面加载**里读取 Secret 并用它生成 TOTP 提交。
        """
        pg = self.page
        pg.goto(UI, wait_until="domcontentloaded", timeout=60000)
        pg.wait_for_timeout(2000)
        if "/ui/" in pg.url and "auth/login" not in pg.url:
            self.logged_in = True
            return True

        pg.fill("#id_username", USER)
        pg.fill("#password", PWD)
        pg.click("button[type=submit]", timeout=10000)
        pg.wait_for_timeout(2500)

        url = pg.url
        if "otp/enable/start" in url:
            # 首次登录：按向导顺序 start -> install-app -> bind（直接 goto，不点按钮）
            pg.goto(BASE + "/core/auth/profile/otp/enable/install-app/",
                    wait_until="domcontentloaded", timeout=30000)
            pg.wait_for_timeout(1500)
            pg.goto(BASE + "/core/auth/profile/otp/enable/bind/",
                    wait_until="domcontentloaded", timeout=30000)
            pg.wait_for_timeout(2000)

        if "otp/enable/bind" in pg.url:
            # 同页读 secret → 生成 TOTP → 提交；失败会刷新出新 secret，循环重试
            for attempt in range(6):
                secret = self._secret_on_page()
                if not secret:
                    break
                code = totp(secret, step=attempt - 2)   # 覆盖服务器时钟偏差 ±2 窗口
                pg.fill("input[name=otp_code]", code)
                pg.locator("a:has-text('下一步'), button:has-text('下一步')").first.click(timeout=10000)
                pg.wait_for_timeout(2500)
                body = pg.locator("body").inner_text()
                if "验证码错误" not in body and "时间不对" not in body and "bind" not in pg.url:
                    # ★ 绑定成功：立刻保存当次 secret（后续登录验证要用它）
                    json.dump({"secret": secret, "bound_at": time.strftime("%Y-%m-%d %H:%M:%S")},
                              open(SECRET_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                    print("[jumpclient] MFA 绑定成功，Secret 已保存：%s" % secret)
                    break
                # 失败后 secret 会刷新，下轮重新读取
        elif "login/mfa" in pg.url or "otp/verify" in pg.url:
            # 已绑定：用保存的 secret 生成验证码（最多试 3 个窗口，避免错误次数过多锁号）
            secret = MFA_SECRET
            if os.path.exists(SECRET_FILE):
                try:
                    secret = json.load(open(SECRET_FILE, encoding="utf-8")).get("secret") or MFA_SECRET
                except Exception:
                    pass
            for step in (0, -1, 1):
                code = totp(secret, step=step)
                pg.fill("input[name=code]", code)
                pg.locator("a:has-text('下一步'), button:has-text('下一步')").first.click(timeout=10000)
                pg.wait_for_timeout(2500)
                body = pg.locator("body").inner_text()
                if "login/mfa" not in pg.url and "验证码错误" not in body:
                    break
                if "锁定" in body:
                    print("[jumpclient] ⚠ 账号被锁定，停止尝试")
                    break

        final = pg.url
        self.logged_in = "/ui/" in final and "auth/login" not in final and "otp/enable" not in final
        self.ctx.storage_state(path=STATE_FILE)
        return self.logged_in

    def api_get(self, path: str, params=None):
        """调 JumpServer API（用登录态 fetch）。"""
        url = BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return self.page.evaluate("""async (u) => {
            const r = await fetch(u, {credentials:'include', headers:{'Accept':'application/json'}});
            const t = await r.text();
            try { return {status:r.status, data:JSON.parse(t)}; }
            catch(e) { return {status:r.status, text:t.slice(0,2000)}; }
        }""", url)

    def api_post(self, path: str, body: dict):
        return self.page.evaluate("""async ({u,b}) => {
            const r = await fetch(u, {method:'POST', credentials:'include',
              headers:{'Content-Type':'application/json','Accept':'application/json'},
              body:JSON.stringify(b)});
            const t = await r.text();
            try { return {status:r.status, data:JSON.parse(t)}; }
            catch(e) { return {status:r.status, text:t.slice(0,2000)}; }
        }""", {"u": BASE+path, "b": body})

    def api_delete(self, path: str):
        return self.page.evaluate("""async (u) => {
            const r = await fetch(u, {method:'DELETE', credentials:'include',
              headers:{'Accept':'application/json'}});
            return {status:r.status, text:(await r.text()).slice(0,1000)};
        }""", BASE+path)


if __name__ == "__main__":
    c = JumpClient(headless=True)
    try:
        ok = c.login()
        print("LOGIN_OK=", ok, "URL=", c.page.url)
        if ok:
            for path in ("/api/v1/users/users/", "/api/v1/users/users/?limit=5"):
                r = c.api_get(path)
                print(path, "->", str(r)[:600])
    finally:
        c.close()
