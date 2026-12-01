# -*- coding: utf-8 -*-
"""登录弹窗检测回归：真实弹窗 OCR 应判登录；真已登录/业务页不误报。"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import monitor_detect as D

PASS = FAIL = 0
def check(name, got, want):
    global PASS, FAIL
    if got == want: PASS += 1; print("  ✅ %s" % name)
    else: FAIL += 1; print("  ❌ %s got=%r" % (name, got))

# 2026-11-26 09:44 左2上/中/下 真实 OCR（腾讯云会话过期「子用户登录」弹窗浮在大盘上）
L2A = ("S腾讯云 | 个控制台 | 腾讯云可观测平台 | 搜索云产品、资源与API | 腾讯云可观测平台 | "
       "云数据库MySQL★ | 帮我分析 | 串监控概览 | 云数据库MySQL实例 | 9-个(cdbro-3x7gllsf,cdbro-jm.. | "
       "o告警管理 | 资源监控 | Dashboard | 云数据库-MySQL-主机监控：CPU利用率 | AIAI工作台 | "
       "←切换登录方式 | 100% | 接入中心 | 80% | 子用户登录 | 报表管理 | 60% | 40% | 全景监控 | 20% | "
       "096 | 登录方式全新升级，支持子用户名 | 08:18 | 08:42 | 08:22 | 08:26 | 08:30 | 08:34 | 08:38 | "
       "云产品监控 | 08:46 | 号D或主账号别名>登录。返回原 | - cdb-1y7jzi13jiot-mysql | -c")
L2B = ("B腾讯云 | M控制台 | 腾讯云可观测平台 | 搜索云产品、资源与API | 腾讯云可观测平台 | 中间件监控 | "
       "帮我分析 | 监控概览 | Mysql数据库-CPU使用率 | 告警管理 | ← 切换登录方式 | Dashboard | 子用户登录 | "
       "AI AI 工作台 | 接入中心 | 52.43 | 0.21 | 登录方式全新升级，支持<子用户 | cdb-1y7jzi1... | cdb-4bjb4b... | "
       "报表管理 | ID 或主账号别>登录。返回原望 | 全景监控 | dashb0ard@100025872584 | 云产品监控 | "
       "ES集群-整体状态 | Prometheus监控 | Grafana 服务 | 应用性能监控 | 登录 | 10.074 | 72.929 | "
       "AI可观测 | 平均CPU使用 | 平均内存使用 | RUM用户体验监控 | RUM | 前端性")
L2C = ("腾讯云 | 个控制台 | 腾讯云可观测平台 | 搜索云产品、资源与， | 腾讯云可观测平台 | "
       "saas集群pod内存使用率（占节点） | 帮我分析 | 监控概览 | 1OT集群pOd-内存使用率（占节点） | "
       "Top5(MAX) | 告警管理 | prodjiot-data-7f6dfc7bc6-t8krc |  Dashboard | prodlpms-service-inspection | "
       "AIAI工作台 | 23.55 | 18 | ←切换登录方式 | 接入中心 | 回报表管理 | 子用户登录 | 全景监控 | "
       "云产品监控 | 登录方式全新升级，支持子用户名 | ID或主账号别多>登录。返回原登 | "
       "iam集群pod-内存使用率（占节点） | Top8 (MAX) | Prometheus监控 | 20%")

# 弹窗背景丰富（edge 高），模拟 metrics：edge_density=0.14（大盘级别）
RICH = {"edge_density": 0.14}

print("=== 真实登录弹窗 OCR（2026-11-26 左2上/中/下）===")
for name, ocr in (("左2上", L2A), ("左2中", L2B), ("左2下", L2C)):
    hit, why = D.login_verdict(ocr, RICH, {})
    check("%s 判登录（弹窗，背景丰富）" % name, hit is not None, True)
    check("%s 命中专属词" % name, (hit or "") in ("子用户登录", "切换登录方式"), True)

print("\n=== 真·已登录页面不误报 ===")
cases = [
    ("已登录控制台（无登录词）",
     "腾讯云可观测平台 | 中间件监控 | 监控概览 | Mysql数据库-CPU使用率 | 告警管理 | Dashboard | "
     "云产品监控 | Prometheus监控 | Grafana 服务", None),
    ("用户菜单展开（退出登录）",
     "控制台 | 个人信息 | 修改密码 | 退出登录 | 用户名 admin | 概览", None),
    ("个人设置页（修改密码）",
     "账号设置 | 修改密码 | 更换密码 | 保存 | 邮箱绑定 | 个人二维码", None),
    ("业务页含「登录记录」字样",
     "审计中心 | 登录记录 | 操作日志 | 导出报表 | 筛选查询", None),
]
for name, ocr, _ in cases:
    hit, why = D.login_verdict(ocr, RICH, {})
    check("%s → 不判登录" % name, hit is None, True)

print("\n=== 边界：弹窗词与已登录词同时出现 ===")
# 理论上不会同时出现，但保险起见以"已登录"为准
hit, _ = D.login_verdict("子用户登录 | 退出登录 | 控制台", RICH, {})
check("专属词+退出登录 → 仍忽略", hit is None, True)

print("\n=== 2026-09-21 历史误报场景复核 ===")
# 「用户名+密码」+ 提示条文案 → 现在应判登录（弹窗），不再被"切换登录方式"否决
hit, _ = D.login_verdict("用户名 | 密码 | 登录 | 切换登录方式 | 子用户登录 | 忘记密码",
                         {"edge_density": 0.02}, {})
check("整页登录表单（稀疏）判登录", hit is not None, True)

print("\n=== 结果: %d PASS, %d FAIL ===" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
