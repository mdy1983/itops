import json
import urllib.request
import urllib.error

BASE = "/opt/mon-platform"
cfg = json.load(open(BASE + "/conf/config.json", encoding="utf-8"))
dl = cfg.get("dingtalk_login") or {}
bot = cfg.get("bot") or {}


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
        return e.code, e.read().decode("utf-8", "replace")[:400]
    except Exception as e:
        return -1, "%s: %s" % (type(e).__name__, str(e)[:200])


def app_token(sec):
    req = urllib.request.Request(
        "https://api.dingtalk.com/v1.0/oauth2/accessToken",
        data=json.dumps({"appKey": sec.get("client_id"),
                         "appSecret": sec.get("client_secret")}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    r = json.loads(urllib.request.urlopen(req, timeout=20).read().decode())
    return r.get("accessToken"), r


for name, sec in (("登录应用 dingtalk_login", dl), ("机器人应用 bot", bot)):
    tk, raw = app_token(sec)
    print("\n########## %s (AppKey=%s) ##########" % (name, sec.get("client_id")))
    if not tk:
        print("  取 token 失败:", str(raw)[:200])
        continue
    print("  accessToken OK")
    probes = [
        ("扫码登录·取用户信息 contact/users/me",
         "api.dingtalk.com", "/v1.0/contact/users/me", None),
        ("审批·新增审批实例详情 workflow/processInstances",
         "api.dingtalk.com", "/v1.0/workflow/processInstances",
         {"processInstanceId": "00000000-0000-0000-0000-000000000000"}),
        ("审批·添加评论 workflow/processInstances/comments",
         "api.dingtalk.com", "/v1.0/workflow/processInstances/comments",
         {"processInstanceId": "00000000-0000-0000-0000-000000000000",
          "text": "probe", "commentUserId": "manager"}),
        ("审批·旧版实例详情 topapi/processinstance/get",
         "oapi.dingtalk.com", "/topapi/processinstance/get?access_token=" + tk,
         {"process_instance_id": "00000000-0000-0000-0000-000000000000"}),
        ("审批·旧版加评论 topapi/process/instance/comment/add",
         "oapi.dingtalk.com", "/topapi/process/instance/comment/add?access_token=" + tk,
         {"process_instance_id": "00000000-0000-0000-0000-000000000000",
          "text": "probe", "comment_user_id": "manager"}),
        ("审批·旧版按名称取模板 topapi/process/get_by_name",
         "oapi.dingtalk.com", "/topapi/process/get_by_name?access_token=" + tk,
         {"process_code": "PROC-PROBE"}),
        ("通讯录·按unionId取userid",
         "api.dingtalk.com", "/v1.0/contact/users/{unionId}:getUserIdByUnionId".replace(
             "{unionId}", "dummy"), None),
    ]
    for pname, host, path, body in probes:
        c2, rr = call(host, path, body, token=tk if host == "api.dingtalk.com" else None)
        s = rr if isinstance(rr, str) else json.dumps(rr, ensure_ascii=False)
        print("  %-44s -> %s %s" % (pname, c2, s[:190].replace("\n", " ")))
