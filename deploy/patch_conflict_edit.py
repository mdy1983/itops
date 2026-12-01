# -*- coding: utf-8 -*-
"""转手冲突清单支持人工修正（修正版：conf_trs 行格式按线上真实内容匹配）。
1) conf_rows 多取 mac/post/dev_type/vlan/note；
2) 冲突清单每行加 ✏️ 修正按钮（macEdit 回填）；
3) 表头加“操作”列、无数据 colspan 5→6；
4) 编辑保存(UPDATE) names 归一为使用人、conflict=0 —— 修正为一个人后冲突消失。
备份 + 逐条计数校验(=1) + ast.parse + 读回校验。"""
import shutil, time, ast, sys

P = "/opt/mon-platform/app.py"
bak = "%s.bak-confedit-%d" % (P, int(time.time()))
shutil.copy(P, bak)
src = open(P, encoding="utf-8").read()

edits = []

# 1) conf_rows 多取字段
edits.append((
    "SELECT mac_fmt, name, names, dept, region FROM mac_registry",
    "SELECT mac, mac_fmt, name, names, dept, post, dev_type, region, vlan, note FROM mac_registry",
    "conf_rows 多取字段"))

# 2) conf_trs 加“修正”按钮列（注入 _conf_btn；保留 <b> 与 class='muted' 原格式）
edits.append((
'''    conf_trs = "".join(
        "<tr><td><b>%s</b></td><td>%s</td><td class='muted'>%s</td><td>%s</td><td>%s</td></tr>" % (
            _e(r["mac_fmt"]), _e(r["name"]), _e(r["names"]), _e(r["dept"]),
            _e(r["region"]))
        for r in conf_rows)''',
'''    def _conf_btn(r):
        if not can_write("switch"):
            return ""
        dj = json.dumps({"mac": r["mac"], "dash": "-".join(r["mac"][i:i + 4] for i in (0, 4, 8)),
                         "fmt": r["mac_fmt"], "name": r["name"], "dept": r["dept"], "post": r["post"],
                         "dev": r["dev_type"], "region": r["region"], "vlan": r["vlan"], "note": r["note"]})
        return ("<button type='button' class='btn-sm' data-dj='%s' onclick='macEdit(this)' "
                "title='修正为唯一使用人'>✏️</button>" % dj)
    conf_trs = "".join(
        "<tr><td><b>%s</b></td><td>%s</td><td class='muted'>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            _e(r["mac_fmt"]), _e(r["name"]), _e(r["names"]), _e(r["dept"]), _e(r["region"]),
            _conf_btn(r))
        for r in conf_rows)''',
    "conf_trs 加修正按钮列"))

# 3) 表头加“操作”列
edits.append((
    "<th>部门</th><th>区域</th></tr></thead>",
    "<th>部门</th><th>区域</th><th>操作</th></tr></thead>",
    "表头加操作列"))

# 4) 无数据 colspan 5→6
edits.append((
    """conf_trs or "<tr><td colspan='5' class='muted'>无</td></tr>\"""",
    """conf_trs or "<tr><td colspan='6' class='muted'>无</td></tr>\"""",
    "colspan 5->6"))

# 5) UPDATE SQL: name 后加 names
edits.append((
    "SET mac=%s, mac_fmt=%s, name=%s, dept=%s,",
    "SET mac=%s, mac_fmt=%s, name=%s, names=%s, dept=%s,",
    "UPDATE 加 names 字段"))

# 6) UPDATE SQL: note 后、WHERE 前加 conflict=0
edits.append((
    "note=%s WHERE mac=%s",
    "note=%s, conflict=0 WHERE mac=%s",
    "UPDATE 加 conflict=0"))

# 7) UPDATE 参数: name 后补一个 f["name"]（给 names）
edits.append((
    '(key, macf, f["name"], f["dept"], f["post"], f["dev_type"],',
    '(key, macf, f["name"], f["name"], f["dept"], f["post"], f["dev_type"],',
    "UPDATE 参数补 names"))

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
print("conf_btn 注入:", "def _conf_btn" in chk)
print("操作列表头:", "<th>操作</th>" in chk)
print("colspan=6:", "colspan='6'" in chk)
print("UPDATE names/conflict:", ("names=%s, dept=%s" in chk) and ("conflict=0 WHERE mac=%s" in chk))
print("backup:", bak)
print("DONE")
