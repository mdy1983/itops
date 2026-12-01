# -*- coding: utf-8 -*-
"""OA 审批区域解析单元测试（离线，桩掉 DB）。

覆盖：
- 新表单：网络类型=有线网络 + 区域=B区 → B区有线
- 旧表单：只有 接入区域=A区有线 → A区有线
- 无线：网络类型=无线网络 → 无线
- 区域字段含 A/B/C 区但网络类型缺失 → 仍能定区
- 无区域信息 → region 空（不猜）
"""
import sys, os, json

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mon_oa as M

# 桩掉 DB
M.q = lambda *a, **k: []

PASS = [0]; FAIL = [0]
def check(name, got, want):
    if got == want:
        PASS[0] += 1; print("  PASS  %-52s → %r" % (name, got))
    else:
        FAIL[0] += 1; print("  FAIL  %-52s got=%r want=%r" % (name, got, want))


def parse(vals):
    """只跑 parse_form 的区域部分（复刻 process_event 的逻辑）。"""
    fields = {}
    flat = list(M._flatten(vals))
    nettype = ""
    area = ""
    for v in flat:
        vn = str(v.get("name") or "").strip()
        if not nettype and vn in ("网络类型", "接入方式", "网络接入类型"):
            nettype = M._component_text(v)
        if not area and vn in ("区域", "接入区域", "所在区域", "网络区域", "办公区域"):
            area = M._component_text(v)
    nt = (nettype or "").strip(); ar = (area or "").strip()
    if "无线" in nt:
        fields["region"] = "无线"
    elif ar:
        import re
        hit = ""
        m = re.search(r"([ABCabc])\s*区", ar)
        if m:
            hit = m.group(1).upper() + "区有线"
        else:
            for full in ("A区有线", "B区有线", "C区有线"):
                if full in ar:
                    hit = full; break
        fields["region"] = hit or ("无线" if "无线" in ar else ar)
    elif nt:
        for r in M.MAC_REGIONS:
            if r in nt:
                fields["region"] = r; break
    return fields.get("region", "")


print("\n[1] 本次出问题的新表单")
vals = [
    {"name": "申请人", "value": "孟昊泽"},
    {"name": "需求", "value": '["新增"]'},
    {"name": "新增MAC地址", "value": json.dumps([{"rowValue": [
        {"label": "MAC地址", "value": "e0be-0314-609e"},
        {"label": "设备名称", "value": "台式电脑"},
        {"label": "网络类型", "value": "有线网络"},
        {"label": "区域", "value": "B区"},
    ]}])},
]
check("网络类型=有线网络 + 区域=B区", parse(vals), "B区有线")

print("\n[2] 各种区域取值")
for area, want in (("A区", "A区有线"), ("B区", "B区有线"), ("C区", "C区有线"),
                   ("B 区", "B区有线"), ("b区", "B区有线"),
                   ("A区有线", "A区有线"), ("无线网络", "无线")):
    v = [{"name": "MAC地址", "value": "aabbccddeeff"},
         {"name": "网络类型", "value": "有线网络"},
         {"name": "区域", "value": area}]
    check("区域=%r" % area, parse(v), want)

print("\n[3] 无线与旧表单")
check("只有网络类型=无线网络",
      parse([{"name": "网络类型", "value": "无线网络"}]), "无线")
check("旧表单 接入区域=A区有线",
      parse([{"name": "接入区域", "value": "A区有线"}]), "A区有线")
check("网络类型自带 A区有线",
      parse([{"name": "网络类型", "value": "A区有线"}]), "A区有线")

print("\n[4] 不该误判的")
check("区域=5楼（认不出，保留原文交人工）",
      parse([{"name": "网络类型", "value": "有线网络"},
             {"name": "区域", "value": "5楼"}]), "5楼")
check("区域英文 Building 不误判为B区",
      parse([{"name": "网络类型", "value": "有线网络"},
             {"name": "区域", "value": "Building 3"}]), ("Building 3"))
check("完全没有区域信息 → 空（不猜）",
      parse([{"name": "MAC地址", "value": "aabbccddeeff"}]), "")

print("\n结果：PASS %d / FAIL %d" % (PASS[0], FAIL[0]))
sys.exit(1 if FAIL[0] else 0)
