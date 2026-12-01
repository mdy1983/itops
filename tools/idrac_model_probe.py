# -*- coding: utf-8 -*-
"""抓三台 iDRAC 的型号/序列号/固件版本：
- .201 (2.x, 有 Redfish) -> 用 authenticated Redfish
- .70/.210 (1.x, 无 Redfish) -> 走 iDRAC7 1.x 登录 + /sysmgmt/2012/server
"""
import ssl, json, subprocess, sys, urllib.request, urllib.error, base64

USER, PWD = "root", "YOUR_BMC_PASSWORD"
CTX = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
try:
    CTX.set_ciphers("ALL:@SECLEVEL=0")
except Exception:
    pass
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
CTX.options |= ssl.OP_NO_TLSv1_3


def get(url, auth=None, data=None, headers=None):
    h = dict(headers or {})
    h.setdefault("Accept", "application/json")
    if auth:
        tok = base64.b64encode(("%s:%s" % auth).encode()).decode()
        h["Authorization"] = "Basic " + tok
    req = urllib.request.Request(url, data=data, headers=h, method="POST" if data else "GET")
    try:
        r = urllib.request.urlopen(req, timeout=20, context=CTX)
        return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # noqa
        return -1, str(e)[:160]


def redfish_probe(ip):
    base = "https://%s" % ip
    out = {}
    for path in ("/redfish/v1/Systems/System.Embedded.1",
                 "/redfish/v1/Managers/iDRAC.Embedded.1"):
        st, body = get(base + path, auth=(USER, PWD))
        out[path] = {"status": st}
        try:
            j = json.loads(body)
            out[path]["Model"] = j.get("Model")
            out[path]["SerialNumber"] = j.get("SerialNumber")
            out[path]["FirmwareVersion"] = j.get("FirmwareVersion")
            out[path]["PowerState"] = j.get("PowerState")
        except Exception:
            out[path]["raw"] = body[:200]
    return out


def idrac7_probe(ip):
    base = "https://%s" % ip
    # 1) 登录拿 session
    st, body = get(base + "/cgi/login",
                   data=("user=%s&password=%s" % (USER, PWD)).encode(),
                   headers={"Content-Type": "application/x-www-form-urlencoded"})
    session = ""
    if st in (200, 302):
        # 尝试几种 session 提取
        import re
        m = re.search(r"[?&]st=([A-Za-z0-9]+)", body)
        if m:
            session = m.group(1)
        m2 = re.search(r'"st"\s*:\s*"([A-Za-z0-9]+)"', body)
        if not session and m2:
            session = m2.group(1)
    res = {"login_status": st, "session": session[:20]}
    # 2) 用 session 拉系统信息
    for q in ("/sysmgmt/2012/server",
              "/sysmgmt/2012/server?get=SystemInfo",
              "/sysmgmt/2015/server"):
        url = base + q
        if session:
            url += ("&" if "?" in url else "?") + "st=" + session
        st2, b2 = get(url, auth=(USER, PWD))
        res[q] = {"status": st2, "snippet": b2[:300]}
    return res


if __name__ == "__main__":
    print("### .201 (2.x Redfish) ###")
    print(json.dumps(redfish_probe("192.0.2.201"), ensure_ascii=False, indent=1))
    for ip in ("192.0.2.70", "192.0.2.210"):
        print("### %s (1.x) ###" % ip)
        print(json.dumps(idrac7_probe(ip), ensure_ascii=False, indent=1))
