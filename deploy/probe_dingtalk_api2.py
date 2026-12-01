import json
import urllib.request
import urllib.error

BASE = "/opt/mon-platform"
cfg = json.load(open(BASE + "/conf/config.json", encoding="utf-8"))
dl = cfg.get("dingtalk_login") or {}
print("=== dingtalk_login 段 ===")
for k in ("enabled", "client_id", "redirect_uri", "auto_bind_by_name", "note"):
    print("  %-18s = %s" % (k, dl.get(k)))
print("  client_secret 前6位 =", str(dl.get("client_secret"))[:6], "(len=%s)" % len(str(dl.get("client_secret") or "")))
print("  与 bot 同一应用?    =", dl.get("client_id") == (cfg.get("bot") or {}).get("client_id"))

b = cfg.get("bot") or {}
ak, sk = b.get("client_id"), b.get("client_secret")


def call(host, path, body=None, token=None):
    url = "https://" + host + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["x-acs-dingtalk-access-token"] = token
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return 200, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        return e.code, raw[:500]
    except Exception as e:
        return -1, "%s: %s" % (type(e).__name__, str(e)[:200])


code, r = call("api.dingtalk.com", "/v1.0/oauth2/accessToken",
               {"appKey": ak, "appSecret": sk})
tk = r.get("accessToken") if isinstance(r, dict) else None
print("\nAPP_TOKEN:", code, "OK" if tk else "FAIL")

probes = [
    # 旧版审批（oapi）
    ("oapi topapi/process/get_by_name",
     "oapi.dingtalk.com", "/topapi/process/get_by_name", {"process_code": "PROC-xxx"}),
    ("oapi topapi/processinstance/list",
     "oapi.dingtalk.com", "/topapi/processinstance/list",
     {"process_code": "PROC-xxx", "userid": "manager", "offset": 0, "size": 1}),
    ("oapi topapi/processinstance/comment/add",
     "oapi.dingtalk.com", "/topapi/processinstance/comment/add",
     {"process_instance_id": "x", "comment": "t"}),
    ("oapi topapi/process/list",
     "oapi.dingtalk.com", "/topapi/process/list", {"offset": 0, "size": 1}),
    # 新版审批
    ("v1.0 workflow processes list",
     "api.dingtalk.com", "/v1.0/workflow/processes", {"userId": "manager", "offset": 0, "size": 1}),
    ("v1.0 workflow processes instances",
     "api.dingtalk.com", "/v1.0/workflow/processes/instances",
     {"processInstanceId": "x"}),
    ("v1.0 workflow forms template",
     "api.dingtalk.com", "/v1.0/workflow/forms/schemas/processes",
     {"processCode": "PROC-xxx"}),
    ("v1.0 contact users me",
     "api.dingtalk.com", "/v1.0/contact/users/me", None),
    ("v1.0 robot group messages send (机器人发消息)",
     "api.dingtalk.com", "/v1.0/robot/groupMessages/send", {"msgtype": "text", "text": {"content": "t"}}),
]

print("\n=== 权限探测 ===")
for name, host, path, body in probes:
    c2, rr = call(host, path, body, token=tk)
    s = rr if isinstance(rr, str) else json.dumps(rr, ensure_ascii=False)
    print("  %-48s -> %s %s" % (name, c2, s[:220].replace("\n", " ")))
