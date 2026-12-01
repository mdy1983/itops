# 钉钉接入操作手册 —— IT统一运维平台

> 面向对象：IT 运维（平台管理员）
> 平台地址：`https://itops.example.com`（后端 192.0.2.200:8080，nginx 已在同机反代）
> 钉钉开发者后台：<https://open-dev.dingtalk.com>
> 本手册对应平台版本：2026-11-11（`mon_oa.py` + `app.py` OA 路由）
> **状态：钉钉后台配置已全部完成并验证通过（2026-11-11）**，本文档同时记录实际配置值与踩坑点。

---

## 0. 现状速览（已全部就绪）

| 项 | 状态 |
|---|---|
| 门户钉钉登录路由（`/login/dingtalk` + callback） | ✅ 已实现、已启用 |
| 登录后按钉钉昵称自动绑定平台账号 | ✅ 已实现（`auto_bind_by_name=true`） |
| 网页逐模块权限配置（无权限 / 只读 / 可修改） | ✅ 已实现（系统管理 → 账号管理） |
| OA 审批回调端点 | ✅ 已实现：`POST /oa/dingtalk/callback`（免登录 + 验签） |
| 审批 → MAC 登记 → 交换机配置 → 结果回写 | ✅ 已实现，30 项端到端断言全通过 |
| OA 办理记录页 / 模板映射页 / 接入说明页 | ✅ 已上线（交换机 → OA 审批办理） |
| 钉钉后台：权限开通 | ✅ `Workflow.Instance.Read` / `Workflow.Instance.Write` / `Workflow.Form.Read` 均已开通（无需审批） |
| 钉钉后台：事件订阅 | ✅ HTTP 推送（加密）已保存并通过官方校验；已勾选「审批任务开始，结束，转交」「审批实例开始，结束」 |
| 钉钉后台：登录回调地址 | ✅ 登录 + OA 两个地址均已注册 |
| 模板映射 | ✅ 已写入 2 条（网络接入→新增 / 离职→删除，审批通过时触发） |

平台使用的钉钉应用（企业内部应用）：

| 项 | 值 |
|---|---|
| 应用名称 | **IT运维机器人**（AppId `5010061240`） |
| AppKey（client_id） | `ding2up00c5oasi3fnua` |
| AppSecret | 已配置在 `conf/config.json → dingtalk_oa`（不外传） |
| CorpId | `dingc268a9c97be7590affe93478753d9884`（深圳市示例云科技有限公司） |
| 回调地址（登录） | `https://itops.example.com/login/dingtalk/callback` |
| 回调地址（OA 事件） | `https://itops.example.com/oa/dingtalk/callback` |
| 事件订阅推送方式 | **HTTP 推送**（加密模式） |
| 加密 aes_key / 签名 token | 已配置在 `conf/config.json → dingtalk_oa`（aes_key 43 位仅 a-zA-Z0-9；token 32 位） |

> 注：原先 `dingtalk_login` 段里的另一套 AppKey（`dingpjorlbx3a7rm8brz`）**已失效**
> （钉钉返回 `invalidClientIdOrSecret`），现已统一到上面这个可用应用。

---

## ⚠️ 0.1 本次踩过的四个坑（务必保留，避免回退后再犯）

| # | 坑 | 正确做法 |
|---|---|---|
| 1 | **AES 的 IV 用错** | IV = `Base64_Decode(aes_key + "=")` 的**前 16 字节**（AESKey 前 16 字节），**不是** aes_key 字符串的前 16 个字符 |
| 2 | **owner_key 用错** | 后台「事件订阅」是**按应用维度**推送，owner_key = **AppKey**（`ding2up00c5oasi3fnua`），不是 CorpId。（CorpId 只适用于老的 `register_call_back` 接口按企业维度注册的场景） |
| 3 | **aes_key 字符集非法** | EncodingAESKey 固定 43 位，**只能**用 `a-z A-Z 0-9`（62 字符）。含 `+` `/` 会导致 Base64 解码长度不对、钉钉校验失败 |
| 4 | **解密失败返回明文** | 解密失败时**也必须返回加密的 success**（`{msg_signature,timeStamp,nonce,encrypt}`）。返回明文 `{"msg":"success"}` 会让后台保存报「HTTP请求结果校验返回字段值失败」，且事件订阅列表不出现 |

明文结构（加解密对称）：

```
encrypt = Base64(AES_CBC_PKCS7(random(16) + msg_len(4,网络字节序) + msg + owner_key))
```

---

## 1. 需求一：门户「钉钉登录」

### 1.1 钉钉后台操作步骤

**① 进入应用详情**
开发者后台 → 应用管理 → 企业内部应用 → 找到 AppKey 为 `ding2up00c5oasi3fnua` 的应用 → 点进详情。

**② 配置回调地址（登录与分享）**
左侧「应用能力」→ **登录与分享**（部分版本叫「登录与免登」）→ 「添加回调地址」→ 填：

```
https://itops.example.com/login/dingtalk/callback
```

要点：
- 必须以 `https://` 开头；域名需已备案；
- **必须与平台 `conf/config.json → dingtalk_login.redirect_uri` 完全一致**（含路径、大小写、尾部斜杠）；
- 一个应用可添加多个回调地址。

**③ 申请权限（个人权限）**
左侧「权限管理」→「个人权限」→ 搜索并申请：

| 权限名称 | 权限标识 | 用途 | 状态 |
|---|---|---|---|
| 通讯录个人信息读权限 | `Contact.User.Read` | 扫码登录后换取用户昵称 / unionId | ✅ 已开通（无需审批） |

> 未开通时平台会提示：`应用尚未开通所需的权限：[Contact.User.Read]`。

**④ 发布版本**
「版本管理与发布」→ 创建版本 → 填版本号/备注 → **发布**。
> 修改回调地址或权限后**必须重新发布**，否则线上仍走旧配置。

### 1.2 平台侧（已完成，无需你操作）

- `conf/config.json → dingtalk_login`：`enabled=true`、client_id/client_secret 已填、redirect_uri 已设；
- 登录按钮已出现在 `https://itops.example.com/login`；
- 登录成功后按**钉钉昵称 = 平台账号「显示名」**自动绑定并写入 `unionId`。

### 1.3 登录后如何配置这个人的网页权限

1. **系统管理 → 账号管理** → 「新建账号」
   - **显示名必须填成与钉钉昵称一致**（否则自动绑定匹配不到，需要管理员在账号列表手动「绑定」）；
   - 角色：`管理员` / `只读用户`；
2. 在同一页为该账号逐模块设置权限，每个模块三选一：

| 模块 | 说明 |
|---|---|
| 展厅大屏 | 展厅大屏监控与事件日志 |
| 交换机 | 交换机设备、ARP/对外流量、3D 拓扑、VLAN 关系图、**MAC 地址登记**、**OA 审批办理** |
| 服务器 | 服务器与 BMC 硬件监控 |
| DNS 管理 | DNS 记录与审计 |
| Nginx 管理 | Nginx 配置索引与检索 |

3. 也可在账号列表点「解绑」，解除该账号与钉钉 unionId 的绑定（下次扫码会重新绑定）。

---

## 2. 需求二：OA 审批 → MAC 登记 + 交换机配置 → 结果回写

### 2.1 业务映射（平台侧已按此实现）

| 钉钉审批模板 | 动作 | 平台行为 |
|---|---|---|
| 研发管理 · **个人设备网络接入申请** | 新增 / 修改登记 | 写 `mac_registry`（source=钉钉审批）→ 联动下发交换机 mac-vlan |
| 人事管理 · **离职申请（员工发起）** | 删除登记 | 删除 `mac_registry` 记录 → 从交换机/AC 撤销该 MAC 配置 |

动作判定默认按模板名关键词（离职→删除、网络接入→新增、变更/修改→修改）；
**推荐在平台「模板映射」里显式指定动作与触发时机**，不依赖关键词。

### 2.2 钉钉后台操作步骤

**① 开启事件订阅（已完成）**
应用详情 →「事件与回调」→「事件订阅」→ 订阅类型选 **审批** → 添加事件：

| 事件 | 含义 | 状态 |
|---|---|---|
| `bpms_instance_change` | 审批实例开始 / 结束（带 result=agree/refuse） | ✅ 已勾选 |
| `bpms_task_change` | 审批任务节点开始 / 结束 / 转交 | ✅ 已勾选 |

**② 填请求地址（回调 URL）**

```
https://itops.example.com/oa/dingtalk/callback
```

保存时钉钉会 POST 一次校验；平台会返回**加密的 success**（明文模式返回 `{"msg":"success"}`），
返回即表示地址合法。必须是**公网可达**的 HTTPS 地址（本平台走 itops.example.com，证书有效至 2026-12-06）。

**③ 选择推送方式与加密模式（已完成）**

- 推送方式：**HTTP 推送**；
- **「加密模式」**：
  - 钉钉后台生成 43 位 `EncodingAESKey`，并设置事件订阅的**签名 token**；
  - 把这两个值填入平台 `conf/config.json`：

    ```json
    "dingtalk_oa": {
      "client_id": "ding2up00c5oasi3fnua",
      "client_secret": "……",
      "aes_key": "<钉钉后台的 EncodingAESKey>",
      "token":    "<钉钉后台的签名 token>",
      "corp_id":  "<企业 CorpId，可留空>"
    }
    ```

  - 改完 `systemctl restart mon-platform` 生效；
- 若选**明文模式**：**必须**填 `dingtalk_oa.token`，否则平台按安全兜底**只记录不执行**
  （避免任何人都能伪造审批事件去改交换机配置）。

**④ 申请审批相关权限（个人权限）**

| 权限名称 | 权限标识 | 用途 | 状态 |
|---|---|---|---|
| 工作流实例读权限 | `Workflow.Instance.Read` | 拉审批实例详情 | ✅ 已开通 |
| 工作流实例写权限 | `Workflow.Instance.Write` | 回写审批单评论 | ✅ 已开通 |
| 工作流模板读权限 | `Workflow.Form.Read` | 列模板 / 取表单 schema | ✅ 已开通 |

> 旧版审批接口（`topapi/processinstance/*`）需要权限 `qyapi_aflow`，新应用一般用不到新版接口即可。
> 平台已统一走新版 `api.dingtalk.com/v1.0/workflow/*` 接口。

**⑤ 获取模板 processCode 并在平台配置映射（已配置，按标题关键词匹配）**

1. 钉钉 → 工作台 → 审批 → 找到目标模板 → 进模板详情 → 复制 **processCode**
   （形如 `PROC-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`）；
2. 平台：**交换机 → OA 审批办理 → 配置模板映射**，当前已有两条：

| title_key | 模板名 | 动作 | 触发时机 |
|---|---|---|---|
| `网络接入` | 个人设备网络接入申请 | **新增登记** | `finish_agree`（审批通过时） |
| `离职` | 员工离职申请 | — | **已停用（enabled=0）**：按需求「离职申请（员工发起）不做任何操作」，只有「离职交接」才触发动作链 |

> `process_code` 留空 → 平台按 `title_key` 命中标题即算。
> 拿到真实 processCode 后填上可做**精确匹配**（优先于关键词），进一步收紧订阅范围。

3. 表单字段名可**留空**（平台自动识别：MAC 地址按值特征识别，使用人/部门/岗位/设备类型/区域/VLAN/备注按组件名关键词识别）；
   若钉钉表单字段名特殊（如同名多个字段），可在此显式指定，例如「MAC地址」「使用人」「接入区域」「VLAN」。

### 2.3 "到某个节点就办理"怎么配

平台侧触发时机（模板映射里的 trigger_type）：

| 取值 | 含义 |
|---|---|
| `finish_agree`（默认） | **审批通过时**办理（推荐：没批不改配置） |
| `finish` | 审批结束时办理（同意/拒绝都办） |
| `start` | 发起即办理 |
| `any` | 任意状态都办 |

若要卡在**中间审批人节点**：在钉钉事件订阅里改订 `bpms_task_change`，
再用该模板的 processCode 精确匹配（钉钉支持按模板订阅，
如 `bpms_task_change/processCode/{processCode}/type/start`），平台侧再按实际节点微调。

### 2.4 结果回写在哪看

| 位置 | 内容 |
|---|---|
| **平台网页**：交换机 → **OA 审批办理** | 每条审批一行：模板、状态（✅已办理/❌失败/⏭已跳过）、MAC、动作、使用人、部门、区域、VLAN、**交换机配置结果与明细**；点「详情」看逐台交换机的下发明细；失败可「重新办理」 |
| **平台网页**：交换机 → MAC 地址登记 | 该条记录来源标注「钉钉审批」，并进入每天 9:00 的 MAC 登记日报 |
| **钉钉审批单** | 自动追加评论：操作类型、MAC、使用人、**交换机配置成功/失败**、下发明细 |
| **钉钉群** | 钉钉审批单评论失败时降级发群消息（走平台机器人 webhook） |

### 2.5 钉钉后台需开通的权限清单（汇总）

| 权限 | 标识 | 用途 | 必须 | 状态 |
|---|---|---|---|---|
| 通讯录个人信息读权限 | `Contact.User.Read` | 门户扫码登录取用户身份 | 登录必须 | ✅ 已开通 |
| 工作流实例读权限 | `Workflow.Instance.Read` | 拉审批实例详情 | OA 必须 | ✅ 已开通 |
| 工作流实例写权限 | `Workflow.Instance.Write` | 回写审批单评论 | 回写钉钉必须 | ✅ 已开通 |
| 工作流模板读权限 | `Workflow.Form.Read` | 列模板、取表单 schema | 可选 | ✅ 已开通 |
| 审批事件订阅 | `bpms_instance_change` / `bpms_task_change` | 接收审批事件推送 | OA 必须 | ✅ 已勾选 |

---

## 3. 联调与排障

### 3.1 联调步骤（建议顺序）

1. 钉钉后台完成上面 ①②③④，发布版本；　← **已完成**
2. 平台 `conf/config.json` 填好 `aes_key` / `token` → `systemctl restart mon-platform`；　← **已完成**
3. 平台配好两条模板映射；　← **已完成**
4. 在钉钉里**发起一条真实测试审批** → 到审批人处通过；
5. 平台「OA 审批办理」看是否出现记录、状态是否为 ✅、交换机配置明细是否正确；
6. 确认钉钉审批单上出现自动评论。

> 已用模拟事件做过端到端验证：加密事件 → 解密 → 模板匹配 → 触发条件判定 → 落 `oa_task` 全部正常；
> `status=failed` 仅因模拟用的 processInstanceId 不是真实审批单（拉不到实例详情），属预期。

### 3.2 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| 后台保存报「HTTP请求结果校验返回字段值失败」 | ① 解密失败时返回了明文 → 必须返回**加密** success；② IV 用错（应为 AESKey 前 16 字节）；③ owner_key 用错（应为 AppKey）；④ aes_key 含 `+` `/` 等非法字符 |
| 后台保存成功但「事件订阅」列表不出现 | 推送方式未保存成功，或事件开关未勾上；重填 aes_key/token/请求网址后点「保存」 |
| OA 回调没记录 | 看 `ops_audit` 表 `kind LIKE 'oa_cb%'`：有 `oa_cb_decrypt_fail` → 解密/验签问题；完全没记录 → 请求没到应用（检查 nginx 与 `mon-platform` 是否 active） |
| OA 回调有记录但状态"跳过" | 触发时机不匹配（`trigger_type`），或事件是 `refuse`/`terminate`；标题关键词没命中 → 检查 `oa_template_map.title_key` |
| 状态"失败"，明细写"拉取审批详情失败" | 测试用的 processInstanceId 不是真实审批单；真实审批单需 `Workflow.Instance.Read` 权限 |
| 登录页没有钉钉按钮 | `dingtalk_login.enabled` 未开或 client_id/secret 缺失 → 看平台「账号管理 → 钉钉账号绑定」区顶部状态 |
| 扫码后提示"钉钉未返回 unionId" | 应用未开 `Contact.User.Read` |
| 提示"redirect_uri 参数非法" | 钉钉后台回调地址与平台 `redirect_uri` 不一致（必须完全相同） |
| 点了登录但报错/没反应 | 应用权限或回调地址改了之后**未重新发布版本** |
| OA 回调没记录 | 钉钉后台事件订阅地址填错 / 选错事件类型 / 未选 HTTP 推送；看平台 `ops_audit` 表 `kind='oa_cb_*'` |
| OA 回调有记录但状态"跳过" | 触发时机不匹配（`trigger_type`），或事件是 `refuse`/`terminate` |
| 状态"失败"，明细写"拉取审批详情失败" | 应用缺 `Workflow.Instance.Write` 权限 |
| 明文模式下全部跳过、只有记录 | 未配 `dingtalk_oa.token`（安全兜底）→ 改加密模式 |
| 交换机配置失败 | 看「详情」里的逐台交换机明细（认证/VLAN/上联口），与手工登记同一套逻辑 |

### 3.3 平台侧可查的位置

- 审批办理记录：`https://itops.example.com/oa`
- 钉钉后台接入说明（含当前配置状态）：`https://itops.example.com/oa/setup`
- 模板映射配置：`https://itops.example.com/oa/templates`
- 回调审计：MySQL `mon_platform.ops_audit`，`kind LIKE 'oa_cb%'`
- 办理明细：`mon_platform.oa_task`（含 `sw_ok` 交换机配置是否成功、`sw_text` 逐台明细）
- 平台日志：`/opt/mon-platform/logs/web.log`

---

## 3.5 离职账号注销（节点级触发 + 动作链）

### 触发条件（已配置）
| 项 | 值 |
|---|---|
| 审批模板 | 离职交接（`title_key=离职交接`） |
| 触发节点 | **运维账号注销** |
| 节点审批人 | **萧君** |
| 触发时机 | 该节点由萧君点击**通过**（`result=agree`） |
| 事件类型 | `bpms_task_change`（审批任务节点事件） |

### 为什么必须用「节点级」而不是「实例结束」
钉钉的 `bpms_instance_change`（实例开始/结束）**没有节点信息**，且实例结束时离职单往往已被走完；
`bpms_task_change` 才带 `taskId`。平台的做法是：
1. 收到 `bpms_task_change` 事件 → 调 `GET /v1.0/workflow/processInstances?processInstanceId=xxx` 拉实例详情；
2. 在返回的 `tasks[]` 里按 **节点名 + 操作人 + 结果** 精确匹配（字段名做了多版本兼容：
   `nodeName/name/approveName/...`、`operator.name/userId/...`）；
3. 匹配上才执行动作链，匹配不上记 `oa_node_no_match` 并跳过（**不会误删**）。

### 动作链（`CHAIN_STEPS`）
| step_key | 动作 | 状态 |
|---|---|---|
| `mac_registry` | 删除该申请人的全部 MAC 登记 | ✅ 已接入 |
| `switch_mac` | 撤销交换机/AC 上的 MAC 配置 | ✅ 已接入 |
| `tencent_cloud` | 注销腾讯云账号 | ⏭ 待接入 |
| `jumpserver` | 注销 Jumpserver 账号 | ⏭ 待接入 |
| `vpn` | 注销 VPN 账号 | ✅ 已接入（H3C SecPath F1000，按「描述」匹配后删除） |
| `encrypt_software` | 删除加密软件账号 | ⏭ 待接入 |

> **未接入的动作一律标记「待人工」，绝不伪装成成功。**
> 接入方式：在 `mon_oa.py` 的 `_run_chain_step()` 里为对应 `step_key` 补上真实接口调用，
> 并把 `CHAIN_STEPS` 里该步的第三个布尔值改为 `True`。

### 申请人是��么确定的
按优先级取表单里的 **离职人 / 被离职人 / 申请人姓名 / 离职申请人 / 申请人 / 离职员工** 字段
（避免误把「审批人」当成被注销对象）；都取不到时退回 `staff_name`。

### 执行结果记录
| 表 | 用途 |
|---|---|
| `oa_task` | 每次触发一条，`action=offboard`、`status=success/failed` |
| `oa_chain_step` | **每个动作一行**：`step_key / step_name / status / detail` |
| `ops_audit` | `oa_node_matched`（节点匹配成功）、`offboard_chain`（汇总）、`mac_del_offboard`（MAC 明细）、`offboard_notify`（通知结果） |

status 取值：`success` / `failed` / `skipped`（待人工）/ `notfound`（无记录）。

### 机器人通知
每次执行后发一条 markdown 到钉钉群，**逐项列出**做了什么、成功还是失败：

```
**离职账号注销执行结果**

- **审批**：离职交接-萧君
- **申请人**：萧君

| 动作 | 结果 | 说明 |
|---|---|---|
| 删除 MAC 登记（网络接入） | ✅ 成功 | 已删除登记 BC:E9:2F:F3:7D:49（A区有线，交付部）；… |
| 撤销交换机 MAC 配置 | ✅ 成功 | ✅ BC:E9:2F:F3:7D:49：198.51.100.15: 删除 成功（vlan 149）；… |
| 注销腾讯云账号 | ⏭ 待人工 | 尚未接入自动接口，需人工在对应系统处理 |
| … | … | … |
```

同时把同一份内容回写到**钉钉审批单评论**。

### 网页查看
- **交换机 → OA 审批办理 → 离职账号注销**（`/oa/offboard`）：动作链配置 + 执行统计（成功/失败/待人工）+ 每次记录的动作明细
- **OA 审批办理详情**（`/oa/task/<id>`）：底部附「离职注销动作链」逐项表格
- **OA 模板映射配置**（`/oa/templates`）：可配置「触发节点名 / 节点审批人 / 启用离职注销动作链 / 动作链」

### 实测结论（2026-11-12）
- 萧君在 `mac_registry` 有 4 条（3 无线 + 1 条 A区有线 VLAN 149）
- 动作链执行后：4 条登记删除 ✅；交换机 `198.51.100.15`/`198.51.100.16` 的 VLAN 149 配置删除 ✅；无线 AC 规则撤销 ✅
- 真实 HTTP 加密推送链路验证通过：平台成功解密 `bpms_task_change` → 识别 `action=offboard` → 进入动作链

---

## 3.6 MFA 多因子认证（2026-11-12 上线）

### 概述
平台登录增加**二次验证**：即使密码正确，未在信任设备上的登录也必须输入
身份验证器 App 的 **6 位动态验证码**才能进网页。钉钉扫码登录同样受此约束。

| 项 | 值 |
|---|---|
| 标准 | TOTP（RFC 6238，HMAC-SHA1，30 秒窗口，容忍 ±1 片） |
| 依赖 | **纯标准库实现**（`mon_mfa.py`），未引入 pyotp/qrcode |
| 验证器 | 钉钉「工作台→更多→安全中心→身份验证器」/ Google Authenticator / Microsoft Authenticator |
| 信任设备上限 | **每账号 2 台**（超出自动淘汰最久未使用的一台） |

### 登录流程
```
密码 + 图形验证码  →  查信任设备
                        ├─ 命中（该电脑在 2 台之内）→ 直接放行，免 MFA
                        └─ 未命中 → 显示「🔐 二次验证」页
                                      → 输入 6 位动态码
                                      → 校验通过 → 记录该电脑 → 进平台
```
第二个阶段凭 `session["mfa_pending"]` 维持，**5 分钟过期**，且校验用户名一致。

### 电脑唯一识别号
```
device_id = SHA256(前端设备指纹 | 服务端 UA 指纹)[:40]
```
* **前端指纹**（`devfp`）：登录页 JS 用 UA / 语言 / 平台 / 屏幕分辨率 / 色深 /
  CPU 核数 / 内存 / 时区 / Canvas 指纹哈希后生成，存 `localStorage['itops_devfp']`
  → 同一浏览器每次一致，刷新不丢；
* **UA 指纹**：服务端算 `SHA256("UA:"+User-Agent)[:32]`，不信任前端自报；
* 两者组合才是最终识别号，任一单独都不足以定位电脑。

### 数据库
| 表 | 用途 |
|---|---|
| `mon_user_mfa` | 信任设备：`user_id / device_id / client_fp / ua_fp / device_label / ua / last_login / last_ip`，唯一键 `(user_id, device_id)` |
| `mon_user.mfa_secret` | TOTP 密钥（Base32） |
| `mon_user.mfa_enabled` | 是否启用 |
| `mon_user.mfa_bound_at` | 绑定时间 |
| `mon_user.mfa_last_code` | 防重放：上一次用过的动态码，不能复用 |

### 页面
| 位置 | 功能 |
|---|---|
| 系统管理 → 账号管理 | MFA 列（状态 + 信任设备数 + 「管理」入口） |
| `/mfa/<uid>` | 生成/重置密钥（显示 otpauth URI + 二维码）、验证启用、启停 MFA、信任设备列表与解绑 |

### 绑定步骤（管理员操作）
1. 账号管理 → 该账号「管理」→ 点「生成密钥并绑定」；
2. 页面显示 **二维码**和**手输密钥**（部分 App 不支持扫码）；
3. 用验证器 App 扫码绑定，生成 6 位动态码；
4. 在页面输入动态码 → 「验证并启用」→ **绑定完成才真正启用**（不验证不会生效）；
5. 之后该账号在这台电脑登录免 MFA；换电脑则需再输一次动态码。

### ⚠️ 实现要点与坑
* **IV / owner_key 不适用于 TOTP**（那是事件订阅的 AES 加解密，别混）。
* **`mfa_last_code` 防重放**：同一动态码不能连续用两次（否则 30 秒内可重放）。
* **循环导入坑**：`mon_mfa.py` 最初写 `from app import FILE_CFG`，
  而 `app.py` 顶部就 `import mon_mfa` → **循环导入**，`FILE_CFG` 取不到 →
  `touch_device` 静默失败 → **信任设备永远不落库**（登录却"正常"，极难发现）。
  修复：`mon_mfa.py` 自己读 `conf/config.json`（`BASE_DIR` 取本文件所在目录）。
* `_audit` 在 app.py 的签名是 `(kind, target, detail, ok=True)`，**没有 by 参数**，
  多传会 TypeError。
* **装饰器错位坑**：往 `users_view()` 前面插入辅助函数时，如果新函数写在了
  `@app.route("/users")` 与 `def users_view():` **之间**，装饰器会挂到辅助函数上
  → `/users` 直接 500（`_mfa_badge() missing 1 required positional argument`）。
  插入辅助函数要在**整个路由装饰器之前**。
* **二维码**：服务器需 `qrcode` 库（已装）；未装时页面会退化为"只显示手输密钥"，
  仍可正常绑定。页面同时给出标准 `otpauth://` URI 供其它 App 使用。
* **密钥展示不依赖 session**：改为按数据库状态判定"待验证"
  （`mfa_secret` 非空 且 `mfa_enabled=0` 且 `mfa_bound_at` 为空），
  这样生成密钥后**刷新页面也不会丢**。
* **平台图形验证码的 sid 必须是 8-64 位十六进制**（`^[0-9a-fA-F]{8,64}$`），
  做自动化测试要用 `"%032x" % int(time.time()*1000)` 这种合法 hex，
  否则会误判"验证码已失效"。
* 平台已有的**图形验证码**（`HMAC(secret_key, sid)` 派生）仍保留，
  它与 MFA 是两层：图形码防爆破，MFA 防密码泄露。

### 当前状态
| 账号 | MFA | 说明 |
|---|---|---|
| 冬雨（管理员） | ✅ 已启用 | 测试用密钥；**建议在页面上重新生成**并用钉钉验证器绑定 |
| admin / viewer / hemengfei | 未启用 | 需要时由管理员在账号管理里逐个启用 |

---

## 3.7 VPN 管理（H3C SecPath F1000 防火墙 SSL VPN 用户）

### 设备与协议
| 项 | 值 |
|---|---|
| 设备 | H3C **SecPath F1000-920-AI**（Comware 7.1.064） |
| 地址 | `198.51.100.1`（Web 界面 `https://198.51.100.1/vpn/frame/index.php`） |
| 协议 | SSH 22，账号 `admin`（密码存 `conf/config.json → vpn_firewall.password`） |
| 参数 | **必须 paramiko 3.4.1**（设备只支持 ssh-rsa；paramiko 5.x 已移除该算法 → `no acceptable host key`） |

配置位置：

```json
"vpn_firewall": {
  "host": "198.51.100.1", "port": 22, "username": "admin",
  "password": "……", "timeout": 20, "save_config": true,
  "default_access_limit": 2, "default_group": "system",
  "default_role": "network-operator", "description_max": 60
}
```

### ⚠️ 三个必须记住的坑
1. **设备只允许一个并发 shell channel** —— 用 `invoke_shell()` 复用同一个会话串行发命令；
   每次 `invoke_shell()` 新开 channel 会报 `Administratively prohibited`。
2. **中文是 GBK 编码** —— 发送命令必须 `cmd.encode("gb18030")`，
   接收必须**逐行**「UTF-8 严格 → 失败回退 GB18030」。
   用 UTF-8 发送中文，设备按 GBK 解释后会**存成乱码**（如「平台联调」→ `骞冲彴鑱旇皟`）。
3. **`display local-user` 不含描述列** —— 只有 `display current-configuration` 里有
   `description`，所以拉用户列表要走配置解析，不能用 `display local-user`。

### CLI 对照表
| 操作 | 命令 |
|---|---|
| 查看全部用户 | `display current-configuration`（解析 `local-user <name> class network` 段） |
| 新增 | `system-view` → `local-user <name> class network` → `description` / `service-type sslvpn` / `password simple <明文>` / `access-limit N` / `authorization-attribute user-role network-operator` / `identity-group system` → `quit` → `save` |
| 修改 | 进入 `local-user <name> class network` 视图改对应项 |
| 删除 | `system-view` → `undo local-user <name> class network` → `save` |

### 网页功能
| 位置 | 功能 |
|---|---|
| 导航「**VPN**」 | SSL VPN 用户列表（用户名 / 描述 / 用户组 / 可用服务 / 角色 / 并发上限 / 状态） |
| `/vpn?q=关键字` | 按用户名、描述、用户组搜索 |
| `/vpn?sync=1` 或「🔄 立即同步」 | 立刻从防火墙拉取全量 |
| 「➕ 新增 SSL VPN 用户」 | 直接下发到防火墙；「描述」填**使用人姓名** |
| 行内「修改」 | 折叠表单改描述 / 密码 / 并发上限 / 用户组 / 状态（密码留空=不改） |
| 行内「删除」 | `undo local-user`，带二次确认，**不可撤销** |

### 自动同步
`tools/collect.py → collect_vpn()`，由 `mon-collector.timer`（每分钟）触发，
按 `app_config.interval_vpn` 节流 —— **默认 360 分钟（6 小时）**。

> ⚠️ `due()` 读的是 **`app_config` 表**，不是 `conf/config.json`。
> 只改 config.json 不生效，必须写库：
> `INSERT INTO app_config (k,v,label,grp) VALUES ('interval_vpn','360','VPN 同步间隔（分钟）','interval')`

### 数据库
| 表 | 用途 |
|---|---|
| `vpn_user` | SSL VPN 用户快照（`username` 主键，`description` 存人名，有索引） |
| `vpn_op_log` | 增删改操作日志（`op` = add/mod/del/sync，`by_user` 操作人） |
| `ops_audit` | 同样记录高危操作（`vpn_add` / `vpn_modify` / `vpn_delete` / `vpn_sync`） |

### 离职注销联动（vpn 步骤已接入）
动作链 `CHAIN_STEPS` 里 `vpn` 步骤已由「待人工」改为**已接入**：

1. 从审批表单取**申请人姓名**（离职人 / 被离职人 / 申请人姓名 …，避开「审批人」）；
2. 连防火墙拉全量用户，按「**描述**」列匹配：
   - **精确匹配优先**（描述 == 姓名）；
   - 精确未命中则**包含匹配**（如「李阳(员工申请)」匹配「李阳」）；
3. 命中则逐个 `undo local-user <name> class network`；
4. 机器人消息逐项列出：

```
| 注销 VPN 账号 | ✅ 成功 | ✅ wboff01（描述 离职测试甲）：已删除 SSL VPN 用户 wboff01 |
```

未命中描述 → `notfound`「防火墙 SSL VPN 用户中未找到描述匹配「XXX」的用户，无需删除」。

### 实测结论（2026-11-12）
- SSH 登录防火墙成功（Comware 7.1.064），51 个 SSL VPN 用户，中文描述完整。
- 网页增 / 改 / 删闭环通过：新增 `wbtest01` → 描述「平台联调测试用户」→ 改描述/密码/并发数 →
  按描述匹配命中 → 删除 → 防火墙与数据库均无残留，总数恢复 51。
- 离职注销联动：建 `wboff01`（描述「离职测试甲」）→ 模拟「运维账号注销/萧君」事件 →
  动作链 `vpn` 步骤 = **success**，防火墙用户被真实删除，机器人消息正确列出。
- 编码修复前后对比：修复前描述乱码 `骞冲彴鑱旇皟` 且描述匹配失败；修复后往返完全一致、匹配命中。

### 权限
新增权限域 `vpn`（VPN 管理），在「系统管理 → 账号管理」逐模块设置
**无权限 / 只读 / 可修改**。写操作（增删改、同步）需「可修改」。

---

## 3.8 运维平台跳转（统一入口 + 免密登录）

### 概述
新增导航「**平台跳转**」(`/portal`)，把日常运维要用的各平台集中到一页，
点「🔑 一键免密登录」由平台代填账号密码并跳转，**打开即是已登录的首页**。

配置位置：`conf/config.json → portal.platforms`（脚本 `deploy/set_portal_cfg.py` 可一键写入）。

### 平台清单与免密能力
| NO. | 平台 | 地址 | 类型 | 免密 |
|---|---|---|---|---|
| 1 | 防火墙 | `https://198.51.100.1` | H3C Web | ✅ |
| 1 | 核心交换机 | `https://198.51.100.2` | H3C Web | ✅ |
| 2 | 无线控制器 | `https://192.0.2.251` | H3C Web | ✅ |
| 3 | PVE（ARM） | `https://192.0.2.2:8006` | PVE | ✅（走平台反代） |
| 4 | PVE（x86） | `https://192.0.2.10:8006` | PVE | ✅（走平台反代） |
| 5 | vSphere Client | `https://192.0.2.249/ui/` | 旧版客户端 | ⬜ 跳登录页 |
| 5 | vSphere spaceAPI | 同上 | API 账号 | ⬜ 跳登录页 |
| 6 | SAAS 堡垒机 | `https://control.example.com/core/auth/login/` | JumpServer | ⬜ 跳登录页 |
| 8 | 内网堡垒机 | `http://jms.space.com/core/auth/login/` | JumpServer | ⬜ 跳登录页 |

> **后 4 个平台不做自动密码登录**（2026-11-12 用户要求）：
> 点按钮直接跳到对方的**密码登录页**，由用户自行输入账号密码。
> 原因：堡垒机强制 MFA（`{"error":"mfa_required"}`）无法代填动态码；
> vSphere 是旧版客户端 + SAML SSO，浏览器端登录需交互。
>
> **vSphere 特别注意**：`/ui/login` 会强制 302 跳 SAML SSO
> （`/websso/SAML2/SSO/example.com`），本地账号登录入口在登录页里
> （`POST /ui/localLogin` 端点存在），需在页面上切「本地账号」再用
> `administrator@example.com` + 密码登录。
>
> JumpServer 的登录路由是 **`/core/auth/login/`**（从 `assets/js/app.*.js` 的
> 路由表确认）；其它路径虽然也返回 200，但那是 SPA 的 index.html。

### H3C Web 免密原理（防火墙 / 交换机 / AC 三家通用）
1. `POST /wnm/frame/login.php`，参数：
   - **交换机 / AC**：`user_name` + `password` + `ssl` + `host` + `lang`（明文）
   - **防火墙**：改用 `flag`（密文）+ `sec=true` + `pcLoginSec=true`
2. 返回 `{"url":"/wnm/frame/redirect.php?sessionid=xxx&loginid=yyy"}`；
3. 浏览器直接跳该 URL 即可，**sessionid 在 URL 里，不依赖 Cookie**。

**防火墙的 flag 加密算法**（与设备端 `/web/frame/login.js` 的 CryptoJS 一致）：

```
flag = Base64( AES-CBC-PKCS7( pad_len(user) + pad_len(pwd) ) )
key  = "1111111111111111"   iv = "2222222222222222"
pad_len(v) = "0" + len(v) + v   （len < 10 时）否则 len(v) + v
```

> ⚠️ 防火墙的 `.js` 静态资源**必须带 Referer** 才能取到（否则 400），
> 登录请求也要带 `Referer: https://198.51.100.1/web/frame/login.html`。

### PVE 免密原理（走平台反向代理）
1. `POST /api2/json/access/ticket`（`username=root@pam` + 明文密码）→ 拿 `ticket`；
2. PVE 的 ExtJS 前端**必须同源带 `PVEAuthCookie`** 才算登录，
   而 PVE 在 `192.0.2.x.x:8006`，无法给平台域设 Cookie；
3. 因此平台做**反向代理**：`/portal/pve/<pid>/...` 由平台带上 Cookie 取回页面再吐给浏览器，
   HTML/JS 里的绝对路径会被重写成代理前缀；
4. 实测：直接带 `Cookie: PVEAuthCookie=<ticket>` 请求 `/api2/json/access/permissions` 返回 200。

> ⚠️ PVE 9.x 的 `POST /access/ticket`（换 Cookie 的老端点）在这套版本上**不存在**（500），
> 不要照抄网上的老脚本。

### 平台类型与跳转方式
| type | 页面按钮 | 行为 |
|---|---|---|
| `h3c_web` | 🔑 一键免密登录 | 平台代填账号密码 → 302 到带 sessionid 的首页 |
| `pve` | 🔑 一键免密登录 | 平台取 ticket → 302 到 `/portal/pve/<id>/`（反代，已登录态） |
| `generic` | 🔑 打开登录页 | **不代填密码**，直接跳 `login_url`（密码登录页） |

`generic` 类型的平台若未配 `login_url`，则回退用 `url`（首页）。

### 权限
新增权限域 `portal`（平台跳转）：
- **管理员默认全权**（`role=admin` 天然通过）；
- 其他用户需在「系统管理 → 账号管理」把「平台跳转」设为 **只读 / 可修改** 才看得到；
- 未授权用户访问 `/portal` 与 `/portal/login` 一律 **403**。

### 密码可见性
- **管理员**：页面直接显示各平台密码（便于复制到别处登录）；
- **非管理员**：只显示「已配置」，不显示明文；
- 密码只存于 `conf/config.json`（服务器本地，权限 600），不进数据库。

### 实测结论（2026-11-12）
- 9 个平台从 161.200 全部可达 ✅
- H3C 三家（防火墙 / 核心交换机 / 无线控制器）免密登录成功，返回有效 sessionid ✅
- PVE 两台免密登录成功（ARM 集群 `space-pve-arm`、x86 集群 `space-pve`），
  反代首页返回 200 且已是登录态 ✅
- 堡垒机两家确认启用 MFA，标注为手动登录 ✅
- 非授权用户（viewer）访问 `/portal` 与 `/portal/login` 均 403 ✅

---

## 4. 已部署内容清单（可回滚）

| 文件 | 变更 |
|---|---|
| `/opt/mon-platform/mon_oa.py` | 新增（OA 回调 + 解密验签 + 办理 + 回写）；2026-11-11 修正 IV / owner_key / 解密失败回包；2026-11-12 新增节点级触发 + 离职注销动作链 |
| `/opt/mon-platform/app.py` | 新增 OA 路由/页面、导航入口、回调免登录白名单、接入说明页 |
| `/opt/mon-platform/conf/config.json` | 新增 `dingtalk_oa` 段；`dingtalk_login` 凭证修正为有效应用 |
| `/opt/mon-platform/mon_mfa.py` | 新增（MFA/TOTP + 信任设备，标准库实现） |
| `/opt/mon-platform/mon_vpn.py` | 新增（防火墙 SSL VPN 用户采集/增删改，GBK 编解码 + 单会话 SSH） |
| `/opt/mon-platform/tools/collect.py` | 2026-11-12 新增 `collect_vpn()` + 调度项（`interval_vpn`=360 分钟） |
| `/opt/mon-platform/mon_portal.py` | 新增（运维平台跳转：H3C/PVE 自动登录 + PVE 反代） |
| `/opt/mon-platform/conf/config.json` | 2026-11-12 新增 `portal.platforms` 段（9 个平台含凭据） |
| `/opt/mon-platform/app.py` | 2026-11-12 新增：登录两阶段 MFA、钉钉登录 MFA、账号列表 MFA 列、`/mfa/*` 管理页与路由、MFA 样式 |
| DB `mon_platform` | 新增表 `oa_task`、`oa_template_map`、`oa_cb_seen`、`oa_chain_step`、`mon_user_mfa`、`vpn_user`、`vpn_op_log`；`mon_user` 加 `mfa_secret/mfa_enabled/mfa_bound_at/mfa_last_code`；`app_config` 加 `interval_vpn=360` |

备份：`app.py.bak-oa-*`、`app.py.bak-oa2-*`、`config.json.bak-oa-*`（均在 161.200 对应目录）。
补丁（幂等可重放）：`deploy/patch_oa_platform.py`、`deploy/patch_oa_platform2.py`、`deploy/init_oa_config.py`、`deploy/set_dingtalk_oa.py`。
备份另含 `mon_oa.py.bak-aesfix-*`、`mon_oa.py.bak-offboard-*`、`app.py.bak-offboard-*`。
本地源码副本已同步：`C:\ITops\mon-platform\`、`统一监控平台\deploy\mon-platform\`。
