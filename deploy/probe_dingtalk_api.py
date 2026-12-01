import json
import urllib.request
import urllib.error

BASE = "/opt/mon-platform"
cfg = json.load(open(BASE + "/conf/config.json", encoding="utf-8"))
print("conf top-level keys:", sorted(cfg.keys()))
for sec in ("bot", "dingtalk_login", "dingtalk"):
    c = cfg.get(sec) or {}
    print("[%s] keys=%s enabled=%s" % (sec, sorted(c.keys()), c.get("enabled")))

b = cfg.get("bot") or {}
ak, sk = b.get("client_id"), b.get("client_secret")


def call(path, body=None, token=None, method=None):
    url = "https://api.dingtalk.com" + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["x-acs-dingtalk-access-token"] = token
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method or ("POST" if data else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return 200, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        return e.code, raw[:400]
    except Exception as e:
        return -1, "%s: %s" % (type(e).__name__, str(e)[:200])


code, r = call("/v1.0/oauth2/accessToken", {"appKey": ak, "appSecret": sk})
print("APP_TOKEN:", code, (str(r)[:200] if not isinstance(r, dict) else
                           ("OK expireIn=%s" % r.get("expireIn") if r.get("accessToken")
                            else "FAIL " + str(r)[:200])))
tk = r.get("accessToken") if isinstance(r, dict) else None

if tk:
    probes = [
        ("v1.0 contact users me", "/v1.0/contact/users/me", None),
        ("old topapi user/get", "/topapi/v2/user/get?userid=manager", None),
        ("old topapi processinstance list",
         "/topapi/processinstance/list?process_code=&userid=manager&offset=0&size=1", None),
        ("new v1.0 workflow process list", "/v1.0/workflow/processes?userId=manager", None),
        ("old topapi approval template list",
         "/topapi/process/get_all_template", None),
    ]
    for name, path, body in probes:
        c2, rr = call(path, body, token=tk)
        print("  %-38s -> %s %s" % (name, c2, str(rr)[:180]))
