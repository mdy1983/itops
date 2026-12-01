# -*- coding: utf-8 -*-
import ssl, re, http.cookiejar, urllib.request, urllib.error

USER, PWD = "root", "YOUR_BMC_PASSWORD"
CTX = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
try:
    CTX.set_ciphers("ALL:@SECLEVEL=0")
except Exception:
    pass
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
CTX.options |= ssl.OP_NO_TLSv1_3


def login(ip):
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=CTX),
        urllib.request.HTTPCookieProcessor(cj))
    base = "https://%s" % ip
    req = urllib.request.Request(
        base + "/cgi-bin/login",
        data=("user=%s&password=%s" % (USER, PWD)).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        r = op.open(req, timeout=20)
        body = r.read().decode("utf-8", "replace")
        print("[%s] login status=%s body=%r" % (ip, r.status, body[:200]))
        print("      cookies=%s" % [(c.name, c.value[:40]) for c in cj])
        # 用 cookie 再访问数据 API
        for path in ("/sysmgmt/2012/server", "/sysmgmt/2015/server"):
            try:
                r2 = op.open(urllib.request.Request(base + path), timeout=20)
                b2 = r2.read().decode("utf-8", "replace")
                print("   %s -> %s len=%d : %s" % (path, r2.status, len(b2), b2[:160]))
            except Exception as e:
                print("   %s ERR %s" % (path, str(e)[:120]))
    except Exception as e:
        print("[%s] login ERR %s" % (ip, str(e)[:160]))


if __name__ == "__main__":
    for ip in ("192.0.2.70", "192.0.2.210"):
        print("==== %s ====" % ip)
        login(ip)
        print()
