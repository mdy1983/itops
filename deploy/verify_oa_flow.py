"""OA 审批自动办理 —— 端到端功能验证（mock 审批详情 + mock 交换机下发，不碰真实配置）。"""
import sys

sys.path.insert(0, "/opt/mon-platform")
import mon_oa as m

FAIL = []


def ck(cond, label):
    print(("  [PASS] " if cond else "  [FAIL] ") + label)
    if not cond:
        FAIL.append(label)


FAKE_VALUES = [
    {"name": "使用人", "value": "测试甲"},
    {"name": "部门", "value": "研发测试部"},
    {"name": "岗位", "value": "工程师"},
    {"name": "设备类型", "value": "笔记本"},
    {"name": "MAC地址", "value": "aa-bb-cc-dd-ee-01"},
    {"name": "接入区域", "value": "A区有线"},
    {"name": "VLAN", "value": "149"},
    {"name": "备注", "value": "OA自动化验证"},
]
FAKE_VALUES2 = [dict(v) for v in FAKE_VALUES]
FAKE_VALUES2[0] = {"name": "使用人", "value": "测试乙"}
FAKE_VALUES2[4] = {"name": "MAC地址", "value": "aa-bb-cc-dd-ee-02"}

CALLS = []


def set_form(values):
    m.fetch_instance = (lambda pid, _v=values:
                        (True, {"processInstanceId": pid, "formComponentValues": _v}))


def fake_switch(op, key, region_new, region_old="", vlan=""):
    CALLS.append({"op": op, "key": key, "region_new": region_new,
                  "region_old": region_old, "vlan": vlan})
    return True, "MOCK-交换机下发成功"


m._apply_switch = fake_switch

PID = "TEST-OA-PID-0001"
MAC = "aabbccddee01"

print("=== 1. 新增（add）===")
set_form(FAKE_VALUES)
r = m.process_event({"EventType": "bpms_instance_change", "processInstanceId": PID,
                     "processCode": "PROC-TEST", "title": "个人设备网络接入申请",
                     "type": "finish", "result": "agree", "staffId": "tester"})
print("   result:", {k: str(v)[:60] for k, v in r.items()})
row = m.q("SELECT * FROM mac_registry WHERE mac=%s", (MAC,), one=True)
ck(bool(row), "mac_registry 已写入登记记录")
ck(row and row["name"] == "测试甲", "使用人=测试甲")
ck(row and row["dept"] == "研发测试部", "部门=研发测试部")
ck(row and row["region"] == "A区有线", "区域=A区有线")
ck(row and row["vlan"] == "149", "VLAN=149")
ck(row and row["source"] == "钉钉审批", "source=钉钉审批")
ck(row and row["conflict"] == 0, "conflict=0")
ck(row and row["names"] == "测试甲", "names 归一为测试甲")
t = m.q("SELECT * FROM oa_task WHERE process_instance_id=%s ORDER BY id DESC LIMIT 1",
        (PID,), one=True)
print("   oa_task:", {k: str(t.get(k))[:70] for k in
                       ("id", "status", "sw_ok", "mac_fmt", "sw_text", "result_text")} if t else None)
ck(t and t["status"] == "success", "oa_task status=success")
ck(t and int(t["sw_ok"] or 0) == 1, "oa_task sw_ok=1（交换机配置成功）")
ck(t and "MOCK" in (t.get("sw_text") or ""), "sw_text 记录了下发明细")
ck(t and t["mac_fmt"] == "AA:BB:CC:DD:EE:01", "mac_fmt 平台格式正确(AA:BB:CC:DD:EE:01)")
op = m.q("SELECT * FROM mac_op_log WHERE mac=%s ORDER BY id DESC LIMIT 1", (MAC,), one=True)
ck(bool(op), "mac_op_log 已记录操作（日报数据源）")
ck(CALLS and CALLS[-1]["op"] == "add" and CALLS[-1]["region_new"] == "A区有线",
   "apply_change(add, A区有线) 已调用")
ck(CALLS and CALLS[-1]["vlan"] == "149", "apply_change 传入 VLAN=149")

print("=== 2. 重复事件幂等 ===")
r2 = m.process_event({"EventType": "bpms_instance_change", "processInstanceId": PID,
                      "processCode": "PROC-TEST", "title": "个人设备网络接入申请",
                      "type": "finish", "result": "agree", "staffId": "tester"})
ck(r2.get("skipped") is True, "重复事件被跳过（幂等）")
ck(len(CALLS) == 1, "重复事件未重复下发交换机配置")

print("=== 3. 修改（edit / MAC 变更）===")
set_form(FAKE_VALUES2)
m.process_event({"EventType": "bpms_instance_change", "processInstanceId": "TEST-OA-PID-0002",
                 "processCode": "PROC-TEST", "title": "个人设备网络接入申请（变更）",
                 "type": "finish", "result": "agree", "staffId": "tester"})
row2 = m.q("SELECT * FROM mac_registry WHERE mac=%s", ("aabbccddee02",), one=True)
ck(bool(row2) and row2["name"] == "测试乙", "变更后新增/更新 MAC 记录（使用人=测试乙）")

print("=== 4. 删除（del：离职申请）===")
set_form(FAKE_VALUES)
m.process_event({"EventType": "bpms_instance_change", "processInstanceId": "TEST-OA-PID-0003",
                 "processCode": "PROC-TEST", "title": "员工离职申请",
                 "type": "finish", "result": "agree", "staffId": "tester"})
gone = m.q("SELECT * FROM mac_registry WHERE mac=%s", (MAC,), one=True)
ck(gone is None, "离职审批后 MAC 登记已删除")
ck(any(c["op"] == "del" for c in CALLS), "apply_change(del) 已调用")
t4 = m.q("SELECT * FROM oa_task WHERE process_instance_id=%s ORDER BY id DESC LIMIT 1",
         ("TEST-OA-PID-0003",), one=True)
ck(t4 and t4["action"] == "del", "动作判定=del")

print("=== 5. 触发条件（审批拒绝不执行）===")
before = len(CALLS)
r3 = m.process_event({"EventType": "bpms_instance_change", "processInstanceId": "TEST-OA-PID-0004",
                      "processCode": "PROC-TEST", "title": "个人设备网络接入申请",
                      "type": "finish", "result": "refuse", "staffId": "tester"})
ck(r3.get("skipped") is True, "审批拒绝(refuse) 不执行办理")
ck(len(CALLS) == before, "拒绝事件未触碰交换机")

print("=== 6. 模板映射（显式字段名 + 动作 + 触发时机）===")
m.ex("DELETE FROM oa_template_map WHERE process_code=%s", ("PROC-TEST2",))
m.ex("""INSERT INTO oa_template_map
        (process_code, title_key, template_name, action, trigger_type, mac_field,
         name_field, region_field, vlan_field, enabled)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1)""",
     ("PROC-TEST2", "离职", "员工离职申请", "del", "finish_agree",
      "网卡MAC", "员工姓名", "所属区域", "网络VLAN"))
FAKE3 = [{"name": "员工姓名", "value": "测试丙"},
         {"name": "网卡MAC", "value": "aa-bb-cc-dd-ee-03"},
         {"name": "所属区域", "value": "无线"},
         {"name": "网络VLAN", "value": "999"}]
set_form(FAKE3)
m.process_event({"EventType": "bpms_instance_change", "processInstanceId": "TEST-OA-PID-0005",
                 "processCode": "PROC-TEST2", "title": "离职-测试丙",
                 "type": "finish", "result": "agree", "staffId": "tester"})
t6 = m.q("SELECT * FROM oa_task WHERE process_instance_id=%s ORDER BY id DESC LIMIT 1",
         ("TEST-OA-PID-0005",), one=True)
ck(t6 and t6["action"] == "del", "模板映射动作生效(action=del)")
ck(t6 and t6["name"] == "测试丙", "显式映射字段名生效（使用人=测试丙）")
ck(t6 and t6["region"] == "无线", "显式映射：区域=无线")
ck(t6 and t6["vlan"] == "999", "显式映射：VLAN=999")
row3 = m.q("SELECT * FROM mac_registry WHERE mac=%s", ("aabbccddee03",), one=True)
ck(row3 is None, "离职（映射 del）后该 MAC 不在登记表中")

print("=== 7. 清理测试数据 ===")
for mac in ("aabbccddee01", "aabbccddee02", "aabbccddee03"):
    m.ex("DELETE FROM mac_registry WHERE mac=%s", (mac,))
    m.ex("DELETE FROM mac_op_log WHERE mac=%s", (mac,))
m.ex("DELETE FROM oa_task WHERE process_instance_id LIKE %s", ("TEST-OA-PID-%",))
m.ex("DELETE FROM oa_template_map WHERE process_code=%s", ("PROC-TEST2",))
m.ex("DELETE FROM oa_cb_seen")
left = m.q("SELECT COUNT(*) AS c FROM mac_registry WHERE mac IN "
           "('aabbccddee01','aabbccddee02','aabbccddee03')")
ck(int(left[0]["c"]) == 0, "测试登记记录已清理")
left2 = m.q("SELECT COUNT(*) AS c FROM oa_task WHERE process_instance_id LIKE %s",
            ("TEST-OA-PID-%",))
ck(int(left2[0]["c"]) == 0, "测试审批记录已清理")

print("\nRESULT:", "ALL_PASS" if not FAIL else ("FAILED(%d): %s" % (len(FAIL), FAIL)))
