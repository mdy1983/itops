# -*- coding: utf-8 -*-
"""MAC 登记页：区域默认“无线”；有线区域(A/B/C区) VLAN 必填、无线选填。
前端(必填星号+required 动态切换) + 后端(保存前校验) 双保险。备份+计数校验+ast.parse。"""
import shutil, time, ast, sys

P = "/opt/mon-platform/app.py"
bak = "%s.bak-vlanreq-%d" % (P, int(time.time()))
shutil.copy(P, bak)
src = open(P, encoding="utf-8").read()

edits = []

# 1) ropts：无线默认选中
edits.append((
'''        ropts = "".join("<option value='%s'>%s</option>" % (r, r) for r in MAC_REGIONS)''',
'''        ropts = "".join("<option value='%s'%s>%s</option>" % (r, " selected" if r == "无线" else "", r) for r in MAC_REGIONS)''',
"ropts 无线默认"))

# 2) 区域 select 加 id + onchange
edits.append((
'''                    "<div><label>区域</label><select name='region'>"''',
'''                    "<div><label>区域</label><select name='region' id='region_sel' onchange='macVlanReq()'>"''',
"区域 select id/onchange"))

# 3) VLAN 字段加星号 + 输入框 id
edits.append((
'''                    "<div><label>VLAN</label><input name='vlan'></div>"''',
'''                    "<div><label>VLAN<span id='vlan_star' style='color:#e5534b'> *</span></label><input name='vlan' id='vlan_input'></div>"''',
"VLAN 星号/id"))

# 4) 注入 macVlanReq() + DOMContentLoaded（放在 macReset 前）
edits.append((
'''function macReset() {''',
'''function macVlanReq() {
  var rs = document.getElementById('region_sel');
  var vi = document.getElementById('vlan_input');
  var star = document.getElementById('vlan_star');
  if (!rs || !vi) return;
  var wired = (rs.value === 'A区有线' || rs.value === 'B区有线' || rs.value === 'C区有线');
  vi.required = wired;
  if (star) star.style.display = wired ? '' : 'none';
}
document.addEventListener('DOMContentLoaded', macVlanReq);
function macReset() {''',
"注入 macVlanReq"))

# 5) macEdit 回填后刷新 VLAN 必填
edits.append((
"macFill(d);",
"macFill(d); macVlanReq();",
"macEdit 刷新"))

# 6) macReset：区域复位为“无线”并刷新 VLAN 必填
edits.append((
'''  ['name', 'dept', 'post', 'dev_type', 'region', 'vlan', 'note'].forEach(function (k) { fm[k].value = ''; });''',
'''  ['name', 'dept', 'post', 'dev_type', 'vlan', 'note'].forEach(function (k) { fm[k].value = ''; });
  fm.region.value = '无线'; macVlanReq();''',
"macReset 复位无线"))

# 7) 服务端校验：有线区域 VLAN 必填
edits.append((
'''        elif not f["name"]:
            flash("使用人（登记人）必填", "error")
        else:''',
'''        elif not f["name"]:
            flash("使用人（登记人）必填", "error")
        elif (f["region"] if f["region"] in MAC_REGIONS else "") in ("A区有线", "B区有线", "C区有线") and not (f["vlan"] or "").strip():
            flash("选择有线区域（A区/B区/C区）时 VLAN 必填", "error")
        else:''',
"服务端 VLAN 校验"))

for old, new, desc in edits:
    n = src.count(old)
    if n != 1:
        print("ABORT: [%s] 匹配 %d 处(期望1)，未写入" % (desc, n))
        sys.exit(1)
    src = src.replace(old, new)

ast.parse(src)
open(P, "w", encoding="utf-8").write(src)
ast.parse(open(P, encoding="utf-8").read())
chk = open(P, encoding="utf-8").read()
print("无线默认 selected:", '" selected" if r == "无线"' in chk)
print("macVlanReq 注入:", "function macVlanReq" in chk)
print("region_sel/vlan_input id:", "id='region_sel'" in chk and "id='vlan_input'" in chk)
print("服务端校验:", '选择有线区域（A区/B区/C区）时 VLAN 必填' in chk)
print("backup:", bak)
print("DONE")
