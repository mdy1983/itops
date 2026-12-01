"""验证：① /oa 页面渲染 ② 加密模式回调端点全链路 ③ 免登录白名单。"""
import base64
import shutil
import json
import os
import struct
import sys
import time

sys.path.insert(0, "/opt/mon-platform")
import mon_oa as m

FAIL = []


def ck(cond, label):
    print(("  [PASS] " if cond else "  [FAIL] ") + label)
    if not cond:
        FAIL.append(label)


print("=== 1. /oa 页面渲染（Flask test client，以 admin 身份）===")
import app as A
c = A.app.test_client()
with c.session_transaction() as s:
    s["uid"] = 1
r = c.get("/oa")
html = r.get_data(as_text=True)
ck(r.status_code == 200, "/oa 返回 200")
ck("OA 审批办理" in html, "页面标题/标题区渲染")
ck("交换机配置" in html, "含「交换机配置」列（回写结果）")
ck("/oa/templates" in html, "含模板映射配置入口")
ck("/oa/setup" in html, "含钉钉后台接入说明入口")
r2 = c.get("/oa/setup")
ck(r2.status_code == 200 and "钉钉" in r2.get_data(as_text=True), "/oa/setup 接入说明页渲染")
r3 = c.get("/oa/templates")
ck(r3.status_code == 200 and "processCode" in r3.get_data(as_text=True), "/oa/templates 映射配置页渲染")
r4 = c.get("/oa/task/999999")
ck(r4.status_code == 404, "/oa/task/<不存在的id> 返回 404")

print("=== 2. 免登录白名单（钉钉服务器无会话也能打到回调）===")
rc = c.post("/oa/dingtalk/callback", data=json.dumps({"EventType": "check_url"}),
            content_type="application/json")
ck(rc.status_code == 200, "回调端点免登录可达（返回 200）")
ck("success" in rc.get_data(as_text=True), "回调端点返回 success")

print("=== 3. 加密模式回调全链路（临时写入测试 aes_key/token）===")
CFG = "/opt/mon-platform/conf/config.json"
bak = CFG + ".bak-oa-test"
shutil.copy2(CFG, bak)
cfg = json.load(open(CFG, encoding="utf-8"))
aes_key = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"   # 43 字符
token = "test-token-123"
corp = "dingcorp12345678"
cfg.setdefault("dingtalk_oa", {})
cfg["dingtalk_oa"]["aes_key"] = aes_key
cfg["dingtalk_oa"]["token"] = token
json.dump(cfg, open(CFG, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
import importlib
importlib.reload(m)

import app as A
A2 = importlib.reload(A)
c = A2.app.test_client()
with c.session_transaction() as s:
    s["uid"] = 1

ts = str(int(time.time()))
nc = "nonce-abc-001"
evt = {"EventType": "bpms_instance_change", "processInstanceId": "ENC-PID-0001",
       "processCode": "PROC-ENC", "title": "个人设备网络接入申请", "type": "start",
       "staffId": "tester", "result": ""}
msg = json.dumps(evt, ensure_ascii=False).encode()
raw = os.urandom(16) + struct.pack(">I", len(msg)) + msg + corp.encode()
raw = m._pkcs7_pad(raw, 32)
enc = m._aes_cbc_encrypt(raw, aes_key)
sign = m.sign_sha1(token, ts, nc, enc)
body = json.dumps({"encrypt": enc})
url = "/oa/dingtalk/callback?timestamp=%s&nonce=%s&sign=%s" % (ts, nc, sign)
rc2 = c.post(url, data=body, content_type="application/json")
ck(rc2.status_code == 200, "加密模式回调返回 200")
out = rc2.get_data(as_text=True)
try:
    j = json.loads(out)
    ck("encrypt" in j and "msg_signature" in j, "加密模式回包为加密 success（符合钉钉要求）")
    dec = m.decrypt_event(j["encrypt"], aes_key, token, ts, nc, j["msg_signature"])
    ck(dec.get("_raw") == "success", "回包解密后为 success")
except Exception as e:
    ck(False, "加密回包解析异常：%s" % e)
time.sleep(2)
row = m.q("SELECT * FROM oa_task WHERE process_instance_id=%s ORDER BY id DESC LIMIT 1",
          ("ENC-PID-0001",), one=True)
ck(bool(row), "加密事件已落库(oa_task)")
ck(row and row["event_type"] == "start", "事件类型=start")
ck(row and row["title"] == "个人设备网络接入申请", "标题解析正确")

print("=== 3b. 恢复配置（去掉测试 aes_key）===")
shutil.copy2(bak, CFG)
os.remove(bak)
importlib.reload(m)
ck(not (json.load(open(CFG, encoding="utf-8")).get("dingtalk_oa") or {}).get("aes_key"),
   "测试 aes_key 已从配置移除")

print("=== 4. 错误签名必须被拒绝（安全）===")
before = int(m.q("SELECT COUNT(*) AS c FROM oa_task", one=True)["c"])
ts2 = str(int(time.time()))
nc2 = "nonce-bad-002"
bad_sign = "0" * 40
body2 = json.dumps({"encrypt": m._aes_cbc_encrypt(
    m._pkcs7_pad(os.urandom(16) + struct.pack(">I", 2) + b"{}" + corp.encode(), 32), aes_key)})
rc3 = c.post("/oa/dingtalk/callback?timestamp=%s&nonce=%s&sign=%s" % (ts2, nc2, bad_sign),
             data=body2, content_type="application/json")
ck(rc3.status_code == 200, "错误签名仍返回 200（不暴露错误给钉钉）")
time.sleep(1)
after = int(m.q("SELECT COUNT(*) AS c FROM oa_task", one=True)["c"])
ck(after == before, "错误签名事件未被办理（未新增记录）")
au = m.q("SELECT * FROM ops_audit WHERE kind='oa_cb_decrypt_fail' ORDER BY id DESC LIMIT 1",
         one=True)
ck(bool(au), "错误签名已记入 ops_audit 审计")

print("=== 5. 清理 ===")
m.ex("DELETE FROM oa_task WHERE process_instance_id LIKE %s", ("ENC-PID-%",))
m.ex("DELETE FROM oa_cb_seen")
m.ex("DELETE FROM ops_audit WHERE kind LIKE %s", ("oa_cb_%",))
left = m.q("SELECT COUNT(*) AS c FROM oa_task WHERE process_instance_id LIKE %s",
           ("ENC-PID-%",))
ck(int(left[0]["c"]) == 0, "测试记录已清理")

print("\nRESULT:", "ALL_PASS" if not FAIL else ("FAILED(%d): %s" % (len(FAIL), FAIL)))
