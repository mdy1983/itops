# -*- coding: utf-8 -*-
"""防串屏回归：验证窗口 key 匹配的 IP 边界处理。

核心场景：host=192.0.2.9（屏幕14）绝不能命中标题里含
192.0.2.96（屏幕11）的窗口。
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import vnc_monitor as V

PASS = FAIL = 0
def check(name, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
        print("  ✅ %s" % name)
    else:
        FAIL += 1
        print("  ❌ %s  got=%r want=%r" % (name, got, want))

print("=== IP 边界匹配（_match_key_in_title）===")
TITLE_RS11 = "右侧-屏幕11-机器人巡检地图-192.0.2.96 (DESKTOP-0H6DI78) - RealVNC Viewer"
TITLE_LS14 = "左侧-屏幕14-专家诊断系统-震动分析192.0.2.9 (PC-01) - RealVNC Viewer"
TITLE_BS3 = "后端-屏幕3-AI-Agent 192.0.2.20 (PC-02) - RealVNC Viewer"

# 关键：屏幕14 的 IP 不能命中屏幕11 的窗口
check("ls14 IP 不命中 rs11 窗口",
      V._match_key_in_title(TITLE_RS11, "192.0.2.9"), False)
check("rs11 IP 命中 rs11 窗口",
      V._match_key_in_title(TITLE_RS11, "192.0.2.96"), True)
check("ls14 IP 命中自己的窗口",
      V._match_key_in_title(TITLE_LS14, "192.0.2.9"), True)
check("ls14 IP 不命中 bs3 窗口",
      V._match_key_in_title(TITLE_BS3, "192.0.2.9"), False)

# IP 在标题中间（后面跟空格/括号/结尾）
check("IP 后跟空格算命中",
      V._match_key_in_title("屏 192.0.2.9 (PC) - VNC", "192.0.2.9"), True)
check("IP 在结尾算命中",
      V._match_key_in_title("屏-192.0.2.9", "192.0.2.9"), True)
check("IP 后跟点不算命中(更长的IP)",
      V._match_key_in_title("屏 192.0.2.9.5", "192.0.2.9"), False)
check("IP 前跟数字不算命中",
      V._match_key_in_title("屏 1192.0.2.9", "192.0.2.9"), False)

print("\n=== 名称/hints 仍用普通子串匹配（大小写不敏感）===")
check("名称子串命中",
      V._match_key_in_title(TITLE_LS14, "专家诊断"), True)
check("名称大小写不敏感",
      V._match_key_in_title(TITLE_RS11, "realvnc viewer"), True)
check("无关名称不命中",
      V._match_key_in_title(TITLE_RS11, "专家诊断"), False)
check("空 key 不命中",
      V._match_key_in_title(TITLE_RS11, ""), False)

print("\n=== 全部 24 目标两两 IP 冲突检查 ===")
import json
cfg = json.load(open("config.json", encoding="utf-8"))
hosts = [(t["slug"], t["host"]) for t in cfg["targets"] if t.get("host")]
conflicts = []
for sa, ha in hosts:
    for sb, hb in hosts:
        if sa != sb and ha != hb:
            # 用新规则：ha 作为 key 是否匹配 sb 的"合成标题"
            synth = "屏-%s (PC) - RealVNC Viewer" % hb
            if V._match_key_in_title(synth, ha):
                conflicts.append((sa, ha, sb, hb))
check("新规则下无 IP 串屏冲突", conflicts, [])

print("\n=== 结果: %d PASS, %d FAIL ===" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
