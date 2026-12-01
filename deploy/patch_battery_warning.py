# -*- coding: utf-8 -*-
"""电池问题不算异常，全部改为警告（用户口径 2026-11-09）。

1) tools/collect.py：
   - 电池类传感器 Critical 归入 warn，不再进 crit；
   - 「无具体部件异常、仅整机汇总 h>=2」→ 降级为 warn（电池/CMOS 等未纳管部件），
     文案注明「按警告处理」；
   - st=="warn" 时解除旧的 hardware critical 告警，避免降级后旧告警仍挂 firing。
2) /etc/prometheus/rules/bmc_rules.yml：
   - BmcHardwareCritical 的 severity critical → warning（该规则本来就是
     「无具体部件可解释」才触发，实际就是电池/CMOS 这类未纳管部件）；
   - summary 改为预警口径。
"""
import io, os, time, ast, subprocess

ROOT = os.environ.get("PATCH_ROOT", "")
COL = (ROOT + "/tools/collect.py") if ROOT else "/opt/mon-platform/tools/collect.py"
RULE = "/etc/prometheus/rules/bmc_rules.yml"


def read(p):
    with io.open(p, encoding="utf-8") as f:
        return f.read()


def bak(p):
    b = "%s.bak-battwarn-%d" % (p, int(time.time()))
    io.open(b, "w", encoding="utf-8").write(read(p))
    print("[BAK]", b)


def sub1(src, old, new, tag):
    n = src.count(old)
    assert n == 1, "%s: 期望 1 处，实际 %d" % (tag, n)
    return src.replace(old, new)


# ---------------- collect.py ----------------
c = read(COL)
bak(COL)

c = sub1(c,
    '    s_crit = ["%s[%s]" % (nm, tp or "传感器") for tp, nm, lv in sensors if lv >= 2]\n'
    '    s_warn = ["%s[%s]" % (nm, tp or "传感器") for tp, nm, lv in sensors if lv == 1]\n',
    '    # 电池/CMOS 类问题按用户口径（2026-11-09）不算异常，一律归入警告。\n'
    '    # exporter 目前不采集电池传感器，这里同时兼容将来出现 battery 类型条目。\n'
    '    def _is_battery(tp, nm):\n'
    '        s = ("%s %s" % (tp or "", nm or "")).lower()\n'
    '        return any(w in s for w in ("battery", "cmos", "perc battery",\n'
    '                                   "raid batt", "电池"))\n'
    '\n'
    '    s_crit = ["%s[%s]" % (nm, tp or "传感器") for tp, nm, lv in sensors\n'
    '              if lv >= 2 and not _is_battery(tp, nm)]\n'
    '    s_warn = ["%s[%s]" % (nm, tp or "传感器") for tp, nm, lv in sensors\n'
    '              if lv == 1 or (lv >= 2 and _is_battery(tp, nm))]\n'
    '    bat_crit = ["%s[%s]" % (nm, tp or "传感器") for tp, nm, lv in sensors\n'
    '                if lv >= 2 and _is_battery(tp, nm)]\n',
    "col.sensors")

c = sub1(c,
    '    warn += list(t_warn)\n',
    '    warn += list(t_warn)\n'
    '    if bat_crit:\n'
    '        warn.append("电池异常（按警告处理）：%s" % "、".join(bat_crit[:5]))\n',
    "col.warn")

c = sub1(c,
    '        else:\n'
    '            detail = "；".join(crit) or "整体健康度 Critical"\n'
    '        return "bad", detail, None\n',
    '        else:\n'
    '            detail = "；".join(crit) or "整体健康度 Critical"\n'
    '        # 电池/CMOS 等「未纳管部件」导致的整机汇总 Critical：\n'
    '        # 所有可采集部件（磁盘/卷/内存/CPU/传感器/温度/电源）都正常时，按警告处理。\n'
    '        if not crit and (disk_bad or 0) == 0 and (vol_bad or 0) == 0:\n'
    '            reason = "；".join(warn) or "疑似 CMOS / RAID 电池等未纳管部件"\n'
    '            return "warn", ("整机健康度 Critical（%s，按警告处理）" % reason), reason\n'
    '        return "bad", detail, None\n',
    "col.verdict")

c = sub1(c,
    '                elif st == "warn":\n'
    '                    set_status(cur, did, "warn", detail, mets)\n',
    '                elif st == "warn":\n'
    '                    set_status(cur, did, "warn", detail, mets)\n'
    '                    # 降级为警告后，解掉可能还挂着的旧 hardware critical 告警\n'
    '                    _resolve_kind(cur, did, "hardware")\n',
    "col.resolve")

io.open(COL, "w", encoding="utf-8").write(c)
ast.parse(read(COL))
print("[OK] collect.py patched + ast OK")

# ---------------- bmc_rules.yml ----------------
if os.path.exists(RULE):
    y = read(RULE)
    bak(RULE)
    a = y.index("      - alert: BmcHardwareCritical")
    b = y.index("      - alert: BmcHardwareWarning", a)
    block = y[a:b]
    assert block.count("severity: critical") == 1, "BmcHardwareCritical 块内 severity 不唯一"
    nb = block.replace("severity: critical",
                       "# 电池/CMOS 等未纳管部件导致的整机汇总 Critical 按预警处理（2026-11-09）\n"
                       "          severity: warning")
    nb = nb.replace('summary: "服务器硬件严重故障（{{ $labels.scope }}）"',
                    'summary: "服务器整机健康度 Critical（多为电池/CMOS 等未纳管部件，按预警处理）"')
    y2 = y[:a] + nb + y[b:]
    io.open(RULE, "w", encoding="utf-8").write(y2)
    print("[OK] bmc_rules.yml patched")
else:
    print("[SKIP] rules file not found:", RULE)
print("DONE")
