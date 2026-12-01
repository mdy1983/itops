# 展厅大屏智能巡检与统一运维平台

一个面向**展厅大屏监控**与**IT 基础设施运维**的开源项目，包含两大模块：

1. **展厅大屏 VNC 巡检**（Windows）：定时抓取 VNC 屏幕截图，自动识别黑屏/崩溃/登录页/内容缺失/画面篡改等异常，支持自动刷新自愈与钉钉告警。
2. **统一运维平台**（Linux，Flask + MySQL + Prometheus）：集中管理展厅大屏、交换机、服务器、空调、域名、Nginx 等，提供 Web 界面、告警中心、3D 拓扑、MAC 登记、OA 联动、AI 助手等能力。

> ⚠️ **安全提示**：本项目已做脱敏处理，所有 IP、域名、账号、密码、Webhook、Token 均为示例值。
> 部署前请按 `config.example.json` 填写你自己的真实配置，并**不要提交真实的 `config.json`**（`.gitignore` 已默认排除）。

---

## 目录结构

```
.
├── vnc_monitor.py            # 展厅大屏巡检主程序（每轮独立进程，重载配置）
├── monitor_detect.py         # 画面异常判定（黑屏/崩溃/登录页/内容缺失/变化检测）
├── monitor_alert.py          # 告警去重与冷却
├── monitor_ack.py            # 告警人工确认与状态同步
├── dingtalk_bot.py           # 钉钉机器人（Stream 模式 + Webhook 推送）
├── report.py                 # 日报生成
├── report_server.py          # 报表 Web 服务（截图库/状态一览/明细）
├── screen_recover.py         # 画面自动恢复（点击/刷新）
├── llm_client.py             # AI 模型调用封装
├── eventlog_monitor.py       # Windows 事件日志监控
├── config.example.json       # 主配置模板（巡检目标、钉钉、报表、平台等）
├── install_task.* / *.bat    # Windows 计划任务安装/卸载脚本
├── tools/                    # 运维工具与诊断脚本
├── deploy/                   # 部署辅助脚本
├── linux_port/               # Linux 侧采集端（巡检代理）
└── 统一监控平台/
    └── deploy/
        ├── mon-platform/     # Flask 统一运维平台（Web/API/前端/测试）
        │   ├── app.py        # 主应用
        │   ├── mac_sync.py   # MAC 登记→交换机/AC 联动
        │   ├── mon_oa.py     # 钉钉 OA 审批联动
        │   ├── mon_portal.py # 门户/PVE 反向代理
        │   ├── mon_bmcproxy.py # 服务器 BMC 管理口免密代理
        │   └── test_*.py     # 单元测试
        └── h3c-monitor/      # H3C 交换机 SNMP exporter
```

---

## 核心功能

### 展厅大屏巡检

| 异常类型 | 判定方式 |
|---|---|
| 无画面 / 黑屏 | 灰度均值 < 25 且标准差 < 6 |
| 空白页面 | 灰度标准差 < 6，颜色数 ≈ 1 |
| 登录页面 | OCR 识别登录表单特征（用户名+密码/请输入密码等） |
| 崩溃 / 报错页 | OCR 识别报错关键词（502/ERR_/无法访问等） |
| 内容缺失 | 边缘密度跌破该屏历史基线的 35% |
| 画面变化 | 逐像素对比，变化像素占比超阈值 |
| 截图失败 | VNC 连接/截图命令异常 |

- **自动自愈**：黑屏/崩溃先发刷新键（F5 → Ctrl+R，最多 2 次），仍异常才告警。
- **告警去重**：1:1 登记、冷却窗口、恢复通知一一对应，避免刷屏。
- **人工确认**：钉钉消息内置「确认无异常」按钮，确认后自动消警并同步网页。

### 统一运维平台

- 设备管理（展厅屏/交换机/服务器/空调），状态与指标采集
- 告警中心（分级、确认、静音、推送）
- MAC 地址登记 → 按区域自动下发到交换机 / AC
- 钉钉 OA 审批联动（网络接入、离职注销动作链）
  - 支持一张审批单内**多条 MAC**逐条办理（表格多行不再漏办）
  - 有线 VLAN 按顶级部门分配（开发部 → 150，其余 → 149）
  - 只处理白名单模板，四重安全闸门，办理结果只发群、不写审批评论
- 服务器 BMC 管理口免密跳转（同源反向代理）
- 3D 网络拓扑、Nginx 配置管理、域名管理、AI 助手
- 细粒度账号权限（页面级 只读/可修改）

---

## 快速开始

### 1. 配置

```bash
cp config.example.json config.json
# 编辑 config.json，填写你的 VNC 目标、钉钉 webhook、数据库、平台地址等
```

所有示例 IP 使用文档保留地址段（`192.0.2.x` / `198.51.100.x` / `203.0.113.x`），
示例域名使用 `example.com`，凭据使用 `YOUR_xxx` 占位符。

### 2. 展厅巡检（Windows）

```bash
# 安装 Python 3.10+ 依赖
pip install pillow pytesseract requests paramiko

# 前台运行一轮
python vnc_monitor.py --once

# 安装为计划任务（按需修改 install_task.ps1 中的路径与时间）
powershell -File install_task.ps1
```

### 3. 统一运维平台（Linux）

```bash
cd 统一监控平台/deploy/mon-platform
pip install flask pymysql requests waitress
# 按 config.example.json 建立数据库与表，随后：
python app.py
```

---

## 测试

```bash
python test_window_match.py       # 窗口 IP 边界匹配
python test_login_popup.py        # 登录页识别
cd 统一监控平台/deploy/mon-platform
python test_offboard_rules.py     # 离职注销规则
python test_oa_multimac.py        # 一张审批单多条 MAC 全部办理
python test_region_config.py      # 区域交换机配置
python test_bmcproxy.py           # BMC 代理
```

---

## 许可

本项目代码开源，仅供学习与内部运维参考。使用前请确认符合你所在组织的网络与安全规范。
