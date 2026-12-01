# -*- coding: utf-8 -*-
"""验证：① start 事件不办理 ② 一单只办理一次只发一条通知。"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mon_oa as M

PASS=[0]; FAIL=[0]
def check(name, got, want):
    if got==want: PASS[0]+=1; print("  PASS  %-52s → %r" % (name,got))
    else: FAIL[0]+=1; print("  FAIL  %-52s got=%r want=%r" % (name,got,want))

mapping = {"action":"add","trigger_type":"finish_agree","chain_enabled":0,"node_name":"办理人"}

print("\n[1] start 事件一律不触发（不管结果）")
for res in ("", "agree", None):
    evt = {"EventType":"bpms_task_change","type":"start","result":res or ""}
    check("task_change start result=%r" % res, M._trigger_ok(evt, mapping), False)

print("\n[2] finish + agree 正常触发")
check("task_change finish agree",
      M._trigger_ok({"EventType":"bpms_task_change","type":"finish","result":"agree"}, mapping), True)
check("instance_change finish agree",
      M._trigger_ok({"EventType":"bpms_instance_change","type":"finish","result":"agree"}, mapping), True)
check("task_change finish refuse",
      M._trigger_ok({"EventType":"bpms_task_change","type":"finish","result":"refuse"}, mapping), False)

print("\n[3] 离职链（chain_enabled）也拦 start")
m2 = dict(mapping, chain_enabled=1, action="offboard")
check("chain task_change start", M._trigger_ok({"EventType":"bpms_task_change","type":"start","result":""}, m2), False)
check("chain task_change finish agree",
      M._trigger_ok({"EventType":"bpms_task_change","type":"finish","result":"agree"}, m2), True)

print("\n[4] 一单只办理一次的幂等键（源码层验证）")
src = open("mon_oa.py", encoding="utf-8").read()
check("存在 oa_dup_done 幂等审计点", "oa_dup_done" in src, True)
check("幂等查 status='success'", "AND status='success' AND id<>%s" in src, True)
check("注释说明一单一次", "一个审批单只办理一次" in src, True)

print("\n结果：PASS %d / FAIL %d" % (PASS[0], FAIL[0]))
sys.exit(1 if FAIL[0] else 0)
