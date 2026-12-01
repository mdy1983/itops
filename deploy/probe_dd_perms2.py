import json
import urllib.request
import urllib.error

BASE = "/opt/mon-platform"
cfg = json.load(open(BASE + "/conf/config.json", encoding="utf-8"))
dl = cfg.get("dingtalk_login") or {}
bot = cfg.get("bot") or {}


def raw_call(host, path, body=None, token=None, method=None):
    url = "https://" + host + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["x-acs-dingtalk-access-token"] = token
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method or ("POST" if data else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return 200, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:400]
    except Exception as e:
        return -1, "%s: %s" % (type(e).__name__, str(e)[:200])


def app_token(sec, label):
    print("\n########## %s AppKey=%s ##########" % (label, sec.get("client_id")))
    if not sec.get("client_id") or not sec.get("client_secret"):
        print("  缺少 client_id/client_secret")
        return None
    c, raw = raw_call("api.dingtalk.com", "/v1.0/oauth2/accessToken",
                      {"appKey": sec.get("client_id"),
                       "appSecret": sec.get("client_secret")})
    print("  取 token -> HTTP %s %s" % (c, raw[:220].replace("\n", " ")))
    try:
        j = json.loads(raw)
    except Exception:
        return None
    tk = j.get("accessToken")
    if not tk:
        return None
    probes = [
        ("扫码登录·用户信息 contact/users/me",
         "api.dingtalk.com", "/v1.0/contact/users/me", None),
        ("审批·实例详情 workflow/processInstances",
         "api.dingtalk.com", "/v1.0/workflow/processInstances",
         {"processInstanceId": "00000000-0000-0000-0000-000000000000"}),
        ("审批·加评论 workflow/processInstances/comments",
         "api.dingtalk.com", "/v1.0/workflow/processInstances/comments",
         {"processInstanceId": "00000000-0000-0000-0000-000000000000",
          "text": "probe", "commentUserId": "manager"}),
        ("旧版·实例详情 topapi/processinstance/get",
         "oapi.dingtalk.com", "/topapi/processinstance/get?access_token=" + tk,
         {"process_instance_id": "00000000-0000-0000-0000-000000000000"}),
        ("旧版·加评论 topapi/process/instance/comment/add",
         "oapi.dingtalk.com", "/topapi/process/instance/comment/add?access_token=" + tk,
         {"process_instance_id": "00000000-0000-0000-0000-000000000000",
          "text": "probe", "comment_user_id": "manager"}),
        ("旧版·按名取模板 topapi/process/get_by_name",
         "oapi.dingtalk.com", "/topapi/process/get_by_name?access_token=" + tk,
         {"process_code": "PROC-PROBE"}),
    ]
    for pname, host, path, body in probes:
        c2, rr = raw_call(host, path, body, token=tk if host == "api.dingtalk.com" else None)
        print("  %-42s -> %s %s" % (pname, c2, rr[:170].replace("\n", " ")))
    return tk


app_token(dl, "登录应用 dingtalk_login")
app_token(bot, "机器人应用 bot")
