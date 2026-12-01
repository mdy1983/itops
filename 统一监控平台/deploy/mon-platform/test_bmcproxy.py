# -*- coding: utf-8 -*-
"""BMC 代理单测：Basic Auth 优先、iDRAC 回退、路径重写、缓存。"""
import sys, os, types, base64
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mon_bmcproxy as B

PASS = FAIL = 0
def check(name, got, want):
    global PASS, FAIL
    if got == want: PASS += 1; print("  ✅ %s" % name)
    else: FAIL += 1; print("  ❌ %s got=%r want=%r" % (name, got, want))

class Resp:
    def __init__(self, status, text, headers=None):
        self.status_code = status
        self.content = text.encode("utf-8")
        self.text = text
        self.headers = headers or {"Content-Type": "text/html"}
class ReqMock:
    """request: 第1次 Basic 请求；post: iDRAC 登录；第2次+ session 请求。"""
    def __init__(self, basic_redirect=False):
        self.basic_redirect = basic_redirect
        self.n = 0
        self.calls = []
    def request(self, *a, **kw):
        self.n += 1
        self.calls.append(kw)
        if self.basic_redirect and self.n == 1:
            return Resp(302, "", {"Content-Type": "text/html",
                                  "Location": "https://x/login.html"})
        return Resp(200, '<html><script src="/js/a.js"></script></html>')
    def post(self, *a, **kw):
        return Resp(200, "<root><status>ok</status><authResult>0</authResult>"
                         "<forwardUrl>index.html?ST1=a,ST2=b</forwardUrl></root>")
    def Session(self): return self

def install(mock):
    sys.modules["requests"] = mock
    u = types.ModuleType("urllib3"); u.disable_warnings = lambda: None
    sys.modules["urllib3"] = u

print("=== Basic Auth 头 ===")
h = B._basic_header("root", "YOUR_BMC_PASSWORD")
check("Basic 前缀", h.startswith("Basic "), True)
check("解码正确", base64.b64decode(h.split()[1]).decode(), "root:YOUR_BMC_PASSWORD")

print("\n=== 路径重写 ===")
txt = '<html><script src="/js/prototype.js"></script><link href="/css/main.css"><a href="./images/x.png">x</a></html>'
out = B._rewrite(txt, "/bmc/22", "text/html")
check("绝对路径 /js/ 重写", '"/bmc/22/js/prototype.js"' in out, True)
check("绝对路径 /css/ 重写", '"/bmc/22/css/main.css"' in out, True)
check("相对路径不动", '"./images/x.png"' in out, True)

print("\n=== find_host ===")
B._bmc_conf = lambda: {"hosts": [{"ip": "203.0.113.4", "user": "root", "pwd": "p"}]}
check("按 ip 找到", B.find_host("203.0.113.4")["user"], "root")
check("找不到返回 None", B.find_host("203.0.113.9"), None)

print("\n=== Basic Auth 成功（mock）===")
m = ReqMock(basic_redirect=False); install(m); B._sessions.clear()
st, ct, data, extra = B.proxy(22, "203.0.113.4", "root", "p", "restgui/index.html")
check("状态200", st, 200)
check("带 Authorization", "Authorization" in (m.calls[0].get("headers") or {}), True)
check("路径重写", b"/bmc/22/js/a.js" in data, True)
check("no-store", any(k == "Cache-Control" for k, _ in extra), True)

print("\n=== Basic 跳登录 → 回退 iDRAC（mock）===")
m2 = ReqMock(basic_redirect=True); install(m2); B._sessions.clear()
st, ct, data, extra = B.proxy(23, "203.0.113.5", "root", "p", "restgui/index.html")
check("回退后拿到页面", st, 200)
check("Basic跳登录触发iDRAC登录", m2.n >= 2, True)

print("\n=== 结果: %d PASS, %d FAIL ===" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
