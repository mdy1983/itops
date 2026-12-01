# -*- coding: utf-8 -*-
"""OA 办理结果通知：不写评论 + 一律发机器人群。离线验证。"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mon_oa as M

PASS=[0]; FAIL=[0]
def check(name, got, want):
    if got==want: PASS[0]+=1; print("  PASS  %-50s → %r" % (name,got))
    else: FAIL[0]+=1; print("  FAIL  %-50s got=%r want=%r" % (name,got,want))

# ---- 1. 源码层面：没有 comment_instance 调用 ----
import inspect
src = inspect.getsource(M.process_event)
check("process_event 无 comment_instance 调用", "comment_instance(" in src, False)
check("process_event 有 robot_notify 调用", "robot_notify(" in src, True)

# ---- 2. robot_notify 支持 sign_secret ----
import json as _json
orig_cfg = M._cfg
orig_open = None
calls = []
class FakeResp:
    def read(self): return b'{"errcode":0,"errmsg":"ok"}'
    def __enter__(self): return self
    def __exit__(self,*a): return False

def fake_urlopen(req, timeout=None):
    calls.append(req.full_url)
    return FakeResp()

M._cfg = lambda: {"dingtalk": {"webhook": "https://oapi.dingtalk.com/robot/send?access_token=TEST",
                               "sign_secret": "SEC123"}}
_orig_urlopen = M.urllib.request.urlopen
M.urllib.request.urlopen = fake_urlopen
ok, txt = M.robot_notify("标题", "正文")
check("带 sign_secret 时发送成功", ok, True)
check("URL 追加了 timestamp & sign", ("timestamp=" in calls[-1] and "sign=" in calls[-1]), True)

# 无签名时
M._cfg = lambda: {"dingtalk": {"webhook": "https://oapi.dingtalk.com/robot/send?access_token=TEST"}}
ok2, _ = M.robot_notify("标题", "正文")
check("无 sign_secret 也发送成功", ok2, True)
check("无签名 URL 不含 sign", "sign=" not in calls[-1], True)

# 未配置 webhook
M._cfg = lambda: {}
ok3, why = M.robot_notify("标题", "正文")
check("未配置 webhook 返回失败", ok3, False)
check("失败原因明确", "webhook" in why, True)

M.urllib.request.urlopen = _orig_urlopen
M._cfg = orig_cfg

# ---- 3. errcode 非0 视为失败 ----
class ErrResp:
    def read(self): return b'{"errcode":310000,"errmsg":"sign not match"}'
    def __enter__(self): return self
    def __exit__(self,*a): return False
M.urllib.request.urlopen = lambda req, timeout=None: ErrResp()
M._cfg = lambda: {"dingtalk": {"webhook": "https://x"}}
ok4, why4 = M.robot_notify("t","b")
check("钉钉 errcode!=0 视为失败", ok4, False)
check("失败原因含 errcode", "310000" in why4, True)
M.urllib.request.urlopen = _orig_urlopen
M._cfg = orig_cfg

print("\n结果：PASS %d / FAIL %d" % (PASS[0], FAIL[0]))
sys.exit(1 if FAIL[0] else 0)
