# -*- coding: utf-8 -*-
"""把"区域默认无线 + 有线 VLAN 必填"改动同步到本地两处 app.py 副本（防回灌）。"""
import ast

paths = [
    r"C:\ITops\mon-platform\app.py",
    r"C:\Users\YOUR_USER\WorkBuddy\统一监控平台\deploy\mon-platform\app.py",
]

edits = [
    ('''        ropts = "".join("<option value='%s'>%s</option>" % (r, r) for r in MAC_REGIONS)''',
     '''        ropts = "".join("<option value='%s'%s>%s</option>" % (r, " selected" if r == "无线" else "", r) for r in MAC_REGIONS)''', "ropts"),
    ('''                    "<div><label>区域</label><select name='region'>"''',
     '''                    "<div><label>区域</label><select name='region' id='region_sel' onchange='macVlanReq()'>"''', "region select"),
    ('''                    "<div><label>VLAN</label><input name='vlan'></div>"''',
     '''                    "<div><label>VLAN<span id='vlan_star' style='color:#e5534b'> *</span></label><input name='vlan' id='vlan_input'></div>"''', "vlan field"),
    ('''function macReset() {''',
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
function macReset() {''', "macVlanReq"),
    ("macFill(d);", "macFill(d); macVlanReq();", "macEdit"),
    ('''  ['name', 'dept', 'post', 'dev_type', 'region', 'vlan', 'note'].forEach(function (k) { fm[k].value = ''; });''',
     '''  ['name', 'dept', 'post', 'dev_type', 'vlan', 'note'].forEach(function (k) { fm[k].value = ''; });
  fm.region.value = '无线'; macVlanReq();''', "macReset"),
    ('''        elif not f["name"]:
            flash("使用人（登记人）必填", "error")
        else:''',
     '''        elif not f["name"]:
            flash("使用人（登记人）必填", "error")
        elif (f["region"] if f["region"] in MAC_REGIONS else "") in ("A区有线", "B区有线", "C区有线") and not (f["vlan"] or "").strip():
            flash("选择有线区域（A区/B区/C区）时 VLAN 必填", "error")
        else:''', "server validate"),
]

for p in paths:
    try:
        src = open(p, encoding="utf-8").read()
    except FileNotFoundError:
        print("SKIP(不存在):", p); continue
    ok = True
    for old, new, desc in edits:
        n = src.count(old)
        if n != 1:
            print("ABORT %s [%s] 匹配%d" % (p, desc, n)); ok = False; break
        src = src.replace(old, new)
    if not ok:
        continue
    ast.parse(src)
    open(p, "w", encoding="utf-8").write(src)
    print("OK:", p)
