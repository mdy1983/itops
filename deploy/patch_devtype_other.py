# -*- coding: utf-8 -*-
"""给 MAC 登记页"设备类型"输入框挂 datalist，固化下拉选项：笔记本/手机/台式机/其他。
保留自由输入能力；用正则替换避开占位符省略号的编码问题。备份+计数校验+ast.parse。"""
import shutil, time, ast, sys, re

P = "/opt/mon-platform/app.py"
bak = "%s.bak-devtype-%d" % (P, int(time.time()))
shutil.copy(P, bak)
src = open(P, encoding="utf-8").read()

pat = re.compile(r"<input name='dev_type'[^>]*></div>")
new = ("<input name='dev_type' list='dev_type_opts' placeholder='笔记本 / 手机…'>"
       "<datalist id='dev_type_opts'>"
       "<option value='笔记本'></option><option value='手机'></option>"
       "<option value='台式机'></option><option value='其他'></option>"
       "</datalist></div>")

src2, cnt = pat.subn(new, src)
if cnt != 1:
    print("ABORT: 匹配 %d 处(期望1)，未写入" % cnt)
    sys.exit(1)
ast.parse(src2)
open(P, "w", encoding="utf-8").write(src2)
ast.parse(open(P, encoding="utf-8").read())
chk = open(P, encoding="utf-8").read()
print("其他 选项:", "value='其他'" in chk)
print("datalist:", "id='dev_type_opts'" in chk)
print("四个选项齐全:", all("value='%s'" % x in chk for x in ("笔记本", "手机", "台式机", "其他")))
print("backup:", bak)
print("DONE")
