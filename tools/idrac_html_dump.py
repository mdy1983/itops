# -*- coding: utf-8 -*-
import ssl, urllib.request

CTX = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
try:
    CTX.set_ciphers("ALL:@SECLEVEL=0")
except Exception:
    pass
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
CTX.options |= ssl.OP_NO_TLSv1_3

for ip in ("192.0.2.70", "192.0.2.210"):
    print("########## %s ##########" % ip)
    try:
        r = urllib.request.urlopen(urllib.request.Request("https://%s/" % ip),
                                   timeout=20, context=CTX)
        html = r.read().decode("utf-8", "replace")
        print(html)
    except Exception as e:
        print("ERR", str(e)[:200])
    print()
