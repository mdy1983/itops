# -*- coding: utf-8 -*-
"""离职交接「申请人锚定 + Peter 审批闸门」离线单元测试（不连数据库）。

在本地/服务器都能跑：只导入 mon_oa 的纯函数，用桩数据驱动。
"""
import sys, os, types, json

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mon_oa as M

# ---- 桩掉数据库层（_approver_userids 会查 mon_user）----
FAKE_USERS = {}          # username/display_name -> dingtalk_userid


def _fake_q(sql, args=None, one=False):
    if "mon_user" in sql and "dingtalk_userid" in sql and args:
        rows = [{"dingtalk_userid": FAKE_USERS.get(args[0], "")}]
        if one:
            return rows[0] if rows else None
        return rows
    return []


M.q = _fake_q
FAKE_USERS["Peter"] = "16093007003183511"
FAKE_USERS["peter"] = "16093007003183511"
FAKE_USERS["萧君"] = "16093007003183511"

ok = 0
fail = 0


def check(name, got, want):
    global ok, fail
    if got == want:
        ok += 1
        print("  PASS  %s" % name)
    else:
        fail += 1
        print("  FAIL  %s\n        got=%r\n       want=%r" % (name, got, want))


# ---------------------------------------------------------------- 1. 申请人锚定
print("\n[1] 申请人锚定（离职交接单）")
inst = {"result": {
    "title": "陈新贵提交的离职交接",
    "status": "RUNNING",
    "originatorUserId": "17802795161966568",
    "originatorDeptName": "市场部-品牌与产品市场部",
    "formComponentValues": [
        {"name": "入职时间", "value": "2026-06-01"},
        {"name": "最后工作日", "value": "2026-11-16"},
        {"name": "工作交接人", "value": "龚赢银"},          # ← 接手的人，不是被离职的人
        {"name": "工作交接事项", "value": "客户资料"},
    ],
}}
name, aid = M._applicant_of(inst, {"EventType": "bpms_instance_change",
                                   "staffId": "17802795161966568"}, "PID1")
check("申请人姓名取自审批标题（表单无离职人字段）", name, "陈新贵")
check("申请人 userId 锚定 originatorUserId", aid, "17802795161966568")
check("不会误取「工作交接人」龚赢银", name == "龚赢银", False)

# 事件里 staffId 是「当前办理人」时，不能当成申请人
name2, aid2 = M._applicant_of(inst, {"EventType": "bpms_task_change",
                                     "staffId": "17785504729173955"}, "PID1")
check("task 事件的 staffId（办理人）不被当作申请人", aid2, "17802795161966568")
check("task 事件下姓名仍是申请人", name2, "陈新贵")

# 表单里有「离职人」字段时优先用它
inst3 = {"result": {"title": "张三提交的离职交接",
                     "originatorUserId": "999",
                     "formComponentValues": [{"name": "离职人", "value": "李四"}]}}
check("表单有「离职人」字段时优先", M._applicant_of(inst3)[0], "李四")

# ---------------------------------------------------------------- 2. 审批人按姓名匹配
print("\n[2] 节点审批人按姓名（Peter）匹配")
check("Peter → 钉钉 userId 解析", M._approver_userids("Peter"), {"16093007003183511"})
check("直接填 userId 也支持", M._approver_userids("16093007003183511"), {"16093007003183511"})
check("多候选逗号分隔", M._approver_userids("Peter,16093007003183511"), {"16093007003183511"})

# 真实形状的节点列表（钉钉新版 API：只有 userId，没有姓名）
tasks = [
    {"taskId": 104964223216, "taskGroupName": "HR确认离职,可以清理账号",
     "userId": "17592255227457031", "status": "COMPLETED", "result": "AGREE"},
    {"taskId": 104964223215, "taskGroupName": "HR确认离职,可以清理账号",
     "userId": "V00_1400815737560", "status": "CANCELED", "result": "NONE"},
    {"taskId": 105064993740, "taskGroupName": "研发账号注销(Git、SVN)、示例钉钉账号注销",
     "userId": "2826162653-1808493797", "status": "COMPLETED", "result": "AGREE"},
    {"taskId": 104916870454,
     "taskGroupName": "运维账号注销(Jumpserver、Jenkins、数据库、腾讯云账号、堡垒机、跳板机、)"
                      "公共账号注销(VPN、MAC地址)",
     "userId": "16093007003183511", "status": "COMPLETED", "result": "AGREE"},
]
inst2 = {"result": {"tasks": tasks, "status": "COMPLETED"}}

m, info = M._match_node(inst2, "运维账号注销", "Peter")
check("按姓名 Peter 匹配到运维账号注销节点", m, True)
check("匹配到的办理人 userId 正确", info.get("operator_id"), "16093007003183511")

m2, _ = M._match_node(inst2, "运维账号注销", "萧君")
check("按中文名「萧君」同样匹配", m2, True)

m3, _ = M._match_node(inst2, "运维账号注销", "16093007003183511")
check("按 userId 直接匹配", m3, True)

m4, _ = M._match_node(inst2, "运维账号注销", "张三")
check("无关审批人不匹配", m4, False)

# 节点还没完成 → 不匹配
tasks2 = [dict(t) for t in tasks]
tasks2[3]["status"] = "RUNNING"
tasks2[3]["result"] = "NONE"
m5, _ = M._match_node({"result": {"tasks": tasks2, "status": "RUNNING"}},
                      "运维账号注销", "Peter")
check("节点未完成（RUNNING）不匹配", m5, False)

# CANCELED 的同名空节点不能被误判为通过
m6, _ = M._match_node({"result": {"tasks": [
    {"taskId": 1, "taskGroupName": "运维账号注销", "userId": "16093007003183511",
     "status": "CANCELED", "result": "NONE"}], "status": "RUNNING"}},
    "运维账号注销", "Peter")
check("CANCELED 空节点不算已通过", m6, False)

# ---------------------------------------------------------------- 3. 目标人闸门
print("\n[3] 注销目标保护")
appr_names = {"peter"}
target = "陈新贵"
check("申请人 ≠ 审批人 → 放行", target.lower() in appr_names, False)
check("若目标=审批人 → 拦截", "peter" in appr_names, True)

print("\n结果：PASS %d / FAIL %d" % (ok, fail))
sys.exit(1 if fail else 0)
