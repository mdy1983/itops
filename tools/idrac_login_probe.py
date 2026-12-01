# -*- coding: utf-8 -*-
import ssl, re, urllib.request, urllib.error, base64

USER, PWD = "root", "YOUR_BMC_PASSWORD"
CTX = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
try:
    CTX.set_ciphers("ALL:@SECLEVEL=0")
except Exception:
    pass
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
CTX.options |= ssl.OP_NO_TLSv1_3


def get(url, data=None, headers=None):
    h = dict(headers or {})
    if data:
        h["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=h, method="POST" if data else "GET")
    try:
        r = urllib.request.urlopen(req, timeout=20, context=CTX)
        return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # noqa
        return -1, str(e)[:160]


def inspect(ip):
    base = "https://%s" % ip
    print("##### %s #####" % ip)
    st, html = get(base + "/")
    print("root status", st, "len", len(html))
    # 找 form action
    for m in re.finditer(r'<form[^>]*action=["\']([^"\']+)["\']', html, re.I):
        print("FORM action:", m.group(1))
    # 找可能的型号/服务标签
    for kw in ("PowerEdge", "Model", "model", "ServiceTag", "servicetag", "R6", "R7", "R3", "R4", "T6", "T3"):
        for mm in re.finditer(r'.{0,40}%s.{0,40}' % re.escape(kw), html):
            print("HIT[%s]: %s" % (kw, mm.group(0).strip()[:120]))
    # 试几个常见登录端点
    for ep in ("/cgi/login", "/cgi-bin/login", "/login", "/fwuidispatcher.dll"):
        s2, b2 = get(base + ep, data=("user=%s&password=%s" % (USER, PWD)).encode())
        print("POST %s -> %s (len %d)" % (ep, s2, len(b2)))
    print()


if __name__ == "__main__":
    inspect("192.0.2.70")
    inspect("192.0.2.210")
