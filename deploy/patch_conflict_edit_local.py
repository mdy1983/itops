# -*- coding: utf-8 -*-
"""把"转手冲突清单可人工修正"改动同步到本地两处 app.py 副本（防回灌）。"""
import ast

paths = [
    r"C:\ITops\mon-platform\app.py",
    r"C:\Users\YOUR_USER\WorkBuddy\统一监控平台\deploy\mon-platform\app.py",
]

edits = [
    ("SELECT mac_fmt, name, names, dept, region FROM mac_registry",
     "SELECT mac, mac_fmt, name, names, dept, post, dev_type, region, vlan, note FROM mac_registry",
     "conf_rows"),
    ('''    conf_trs = "".join(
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
     "conf_trs"),
    ("<th>部门</th><th>区域</th></tr></thead>",
     "<th>部门</th><th>区域</th><th>操作</th></tr></thead>", "表头"),
    ("""conf_trs or "<tr><td colspan='5' class='muted'>无</td></tr>\"""",
     """conf_trs or "<tr><td colspan='6' class='muted'>无</td></tr>\"""", "colspan"),
    ("SET mac=%s, mac_fmt=%s, name=%s, dept=%s,",
     "SET mac=%s, mac_fmt=%s, name=%s, names=%s, dept=%s,", "UPDATE names"),
    ("note=%s WHERE mac=%s",
     "note=%s, conflict=0 WHERE mac=%s", "UPDATE conflict"),
    ('(key, macf, f["name"], f["dept"], f["post"], f["dev_type"],',
     '(key, macf, f["name"], f["name"], f["dept"], f["post"], f["dev_type"],', "UPDATE 参数"),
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
