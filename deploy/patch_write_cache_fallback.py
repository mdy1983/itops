# -*- coding: utf-8 -*-
"""修复 write_cache：Redis 不可用时也落盘快照（否则页面永远读旧数据、计数器版本丢失）。"""
import io, time, ast

P = "/opt/mon-platform/mon_traffic.py"
src = io.open(P, encoding="utf-8").read()
old = ('    if r is None:\n'
       '        return False\n')
new = ('    if r is None:\n'
       '        # Redis 不可用时也要落盘：否则页面预加载永远停在旧快照，\n'
       '        # 端口计数器版本也无法持久化（流量列会一直显示 -）。\n'
       '        save_snapshot(data)\n'
       '        return False\n')
assert src.count(old) == 1, "锚点命中 %d 处" % src.count(old)
bak = P + ".bak-wcfallback-%d" % int(time.time())
io.open(bak, "w", encoding="utf-8").write(src)
io.open(P, "w", encoding="utf-8").write(src.replace(old, new))
ast.parse(io.open(P, encoding="utf-8").read())
print("[OK] write_cache fallback patched; backup:", bak)
