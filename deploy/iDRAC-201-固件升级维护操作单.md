# iDRAC 固件升级维护操作单 — 192.0.2.201

> 单号：MNT-2026-1013-201 | 类型：计划维护（固件升级）
> 编制：SRE | 数据来源：本轮对 iDRAC / BMC / 监控机的真实运维访问（racadm / Redfish / SSH）

---

## 一、设备与问题背景

| 项 | 值 |
|---|---|
| 设备 | Dell PowerEdge **R730xd**（业务服务器） |
| 服务标签 SN | **CNWS3007B3000P** |
| 带外管理口 | **192.0.2.201**（iDRAC，**Dedicated 独立网卡**） |
| iDRAC 凭据 | `root` / `YOUR_BMC_PASSWORD`（默认，建议升级后改密，见备注） |
| 当前固件 | **iDRAC 203.0.113.50，装机 2017-12-06（iDRAC8，约 9 年未升级）** |
| BIOS | 2.5.5 |
| 待更新组件（swinventory 提示） | PERC H730 Mini 25.2.2→25.5.4、BP13G+EXP 3.31→3.35 等 |

**问题现象**：iDRAC Web/Redfish 服务对每个请求卡 **15~34 秒**才响应。
**诊断证据**（本轮实测）：
- ping 0.35ms、TLS 握手 0.001s、SSH 进 iDRAC 跑 racadm 秒回 → 网络/主机/登录均正常；
- 唯独 HTTPS：`connect=0.001s` 但 `startxfr=15~26s`（收到请求后卡 17 秒才出响应）；
- 已排除：无 Syslog 目的（`iDRAC.Syslog` 全空/Disabled）、iDRAC 为 Dedicated 网卡、无不可达外部目的；
- **2 次 GracefulRestart + 1 次 `racadm racreset hard` 硬重启均无法恢复速度** → 判定为 iDRAC **固件/控制器层面**问题，重启不可清除。

**影响**：`bmc-exporter` 的 25s 超时反复误判，导致 `bmc_up` 在 0/1 抖动，触发 `BmcDown` 反复"断开/恢复"告警。

**已做止血**（运维侧，已完成）：
- 161.200 `/opt/h3c-monitor/conf/bmc.json` 顶层 `read_timeout 25→60`（备份 `bmc.json.bak-rt-1791855403`），`systemctl restart bmc-exporter`；
- 验证：`bmc_up(192.0.2.201)=1`、无新 `FAST 失败`，抖动告警已止。

**本单目标**：升级 iDRAC with Lifecycle Controller 固件，恢复 Redfish/HTTPS 亚秒级响应，从根上消除慢与监控误判。

---

## 二、影响范围与风险评估

- **宿主主机不受影响**：仅升级 iDRAC/LC 控制器，主机持续运行不重启（iDRAC 为 Dedicated 网卡，已核实）。
- **升级期间 iDRAC 不可用约 10~30 分钟**（控制器重启），期间 `bmc` 硬件监控短暂失效，`bmc_up` 会短暂为 0，属预期，恢复后自动回到 1。
- **风险点**：
  - DUP 包下载错误/版本不匹配 → 升级失败（低概率，iDRAC8 为双固件镜像，失败可自动回退旧版）；
  - 升级过程断电/中断 → iDRAC 可能起不来（需现场/带外 KVM 恢复）。
- **建议窗口**：业务低峰，尽量避开 `9:30–18:00` 监控告警时段；提前知会相关人员会有一次短暂 BMC down。

---

## 三、前置条件（Checklist）

- [ ] 维护窗口已获批，知会相关方
- [ ] 已从 Dell 支持下载正确的 DUP（见第四节）
- [ ] TFTP / HTTP / NFS 共享已就绪（途径 B）**或**可登录 iDRAC Web UI（途径 A）
- [ ] 已记录升级前基线（第五节命令）
- [ ] 跳板机（推荐 192.0.2.200）到 192.0.2.201 网络可达

---

## 四、下载固件 DUP

1. 打开 Dell 支持：`https://www.dell.com/support/home/zh-cn`
2. 输入服务标签 **CNWS3007B3000P** → 选择 **PowerEdge R730xd**
3. 类别选 **iDRAC with Lifecycle Controller**（ Drivers & Downloads ）→ 下载**最新稳定版**
   - iDRAC8 的 DUP：iDRAC 固件为 `.d7` / LC 为 `.d9`（或 Dell 打包的 `.exe`，内含可用于网络更新的文件）
   - 若用网络批量更新，可用 **Dell Repository Manager (DRM)** 生成 `Catalog.xml`
4. 记录下载到的**目标版本号**（用于第五节后比对）

---

## 五、升级前基线记录（务必先做）

在跳板机 192.0.2.200 上执行（密码走变量，不落盘）：

```bash
MON_PWD='YOUR_PASSWORD'  # 161.200 登录口令（此处仅示例，按现场规范）
# 记录升级前版本
racadm -r 192.0.2.201 -u root -p YOUR_BMC_PASSWORD getversion > /tmp/201_before_version.txt
racadm -r 192.0.2.201 -u root -p YOUR_BMC_PASSWORD swinventory > /tmp/201_before_swinv.txt
# 记录升级前 Redfish 响应时间（当前约 15~26s）
curl -k -s -o /dev/null -w "http=%{http_code} startxfr=%{time_starttransfer}s total=%{time_total}s\n" \
  -u root:YOUR_BMC_PASSWORD https://192.0.2.201/redfish/v1/ | tee /tmp/201_before_curl.txt
```

---

## 六、升级途径（三选一）

### 途径 A：iDRAC Web UI（推荐，最稳）

1. 浏览器登录 `https://192.0.2.201`（`root` / `YOUR_BMC_PASSWORD`）。
2. 进入 **维护 (Maintenance) → iDRAC 固件更新 / 系统更新 (System Update)**。
3. 选择**本地上传 DUP**（或 Network Share），上传第四节下载的 DUP。
4. 勾选安装 → 等待完成 → iDRAC 会自动重启，Web 需等其恢复后再登录确认。

### 途径 B：racadm fwupdate（命令行，网络共享）

> iDRAC8 语法；具体 flag 以 `racadm -r 192.0.2.201 -u root -p YOUR_BMC_PASSWORD fwupdate --help` 及所下载 DUP 为准。

```bash
# 把 DUP 放到共享（示例：192.0.2.200 上的 TFTP 目录 / HTTP 目录）
# 假设 DUP 文件为 iDRAC8.d7

# ---- TFTP 方式 ----
racadm -r 192.0.2.201 -u root -p YOUR_BMC_PASSWORD fwupdate -g -u -a 192.0.2.200 -k iDRAC8.d7

# ---- HTTP 方式 ----
racadm -r 192.0.2.201 -u root -p YOUR_BMC_PASSWORD fwupdate -g -u -d 192.0.2.200 -p /http/dup -k iDRAC8.d7

# ---- 用 Catalog 批量更新（DRM 生成）----
racadm -r 192.0.2.201 -u root -p YOUR_BMC_PASSWORD fwupdate -g -u -a 192.0.2.200 -k catalog.xml

# 查看作业队列进度
racadm -r 192.0.2.201 -u root -p YOUR_BMC_PASSWORD jobqueue view
```

### 途径 C：Lifecycle Controller（F10 / 带外 KVM，兜底）

iDRAC 完全不可用时，重启主机按 **F10** 进入 Lifecycle Controller → Platform Update → 从本地/共享更新 iDRAC。需人员到现场或有带外 KVM 权限。

---

## 七、升级后验证

```bash
# 1) 版本确认（应变为第四节记录的目标版本）
racadm -r 192.0.2.201 -u root -p YOUR_BMC_PASSWORD getversion | grep -i "iDRAC Version"

# 2) Redfish 响应时间（关键：应从 15~26s 降到 <1s）
curl -k -s -o /dev/null -w "http=%{http_code} startxfr=%{time_starttransfer}s total=%{time_total}s\n" \
  -u root:YOUR_BMC_PASSWORD https://192.0.2.201/redfish/v1/

# 3) 监控侧确认（在 161.200 上）
curl -s localhost:9120/metrics | grep "bmc_up.*192.0.2.201"      # 应为 1
grep 192.0.2.201 /opt/h3c-monitor/logs/bmc-exporter.log | tail    # 应无 FAST 失败、耗时回落到秒级
```

**验收标准**：`startxfr < 1s`；`bmc_up=1` 稳定；`bmc-exporter` 对 201 单轮采集耗时回到秒级（不再 100~375s）。

---

## 八、回滚方案

- iDRAC8 为**双固件镜像**，升级失败/校验不过会**自动回退旧版**；
- 手动回退：`racadm -r 192.0.2.201 -u root -p YOUR_BMC_PASSWORD fwupdate -g -u -a <TFTP_IP> -k <旧版.d7>`；
- 若 iDRAC 起不来：带外 KVM 进 Lifecycle Controller (F10) → Firmware Rollback；或现场短接/按恢复流程。

---

## 九、应急预案与备注

- 升级期间 `bmc_up` 短暂 0 会触发**一次** `BmcDown`（在 3m for 窗口内，通常仅 1 条），iDRAC 恢复后自动 clear，无需处理。
- 升级成功后，可将 `bmc.json` 的 `read_timeout` 从 60 **改回 25**（恢复正常检测灵敏度；也可保留，无副作用）。
- **安全建议**：升级后修改 iDRAC 默认口令（当前仍是 `root/YOUR_BMC_PASSWORD`），并将新口令同步到 `/opt/h3c-monitor/conf/bmc.json`（权限 600），随后 `systemctl restart bmc-exporter`。
- 顺带可更新 PERC H730 / Backplane 固件（可选，非本单必须）。

---

## 十、关键信息速查

| 项 | 值 |
|---|---|
| iDRAC IP | 192.0.2.201 |
| 服务标签 SN | CNWS3007B3000P |
| iDRAC 账号 | root / YOUR_BMC_PASSWORD |
| 当前 / 目标 iDRAC 版本 | 203.0.113.50 (2017) / 见第四节下载 |
| 监控机 | 192.0.2.200（`/opt/h3c-monitor`），root / `YOUR_PASSWORD` |
| 止血配置 | `bmc.json` `read_timeout=60`（备份 `bmc.json.bak-rt-1791855403`） |
| 历史操作 | 2×GracefulRestart + 1×`racreset hard` + DNS 修正(203.0.113.0→192.0.2.254) |
