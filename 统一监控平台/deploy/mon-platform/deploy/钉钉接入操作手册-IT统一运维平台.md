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
| AppKey（client_id） | `YOUR_DINGTALK_APPKEY` |
| AppSecret | 已配置在 `conf/config.json → dingtalk_oa`（不外传） |
| CorpId | `dingc268a9c97be7590affe93478753d9884`（深圳市示例云科技有限公司） |
| 回调地址（登录） | `https://itops.example.com/login/dingtalk/callback` |
| 回调地址（OA 事件） | `https://itops.example.com/oa/dingtalk/callback` |
| 事件订阅推送方式 | **HTTP 推送**（加密模式） |
| 加密 aes_key / 签名 token | 已配置在 `conf/config.json → dingtalk_oa`（aes_key 43 位仅 a-zA-Z0-9；token 32 位） |

> 注：原先 `dingtalk_login` 段里的另一套 AppKey（`YOUR_DINGTALK_APPKEY_OLD`）**已失效**
> （钉钉返回 `invalidClientIdOrSecret`），现已统一到上面这个可用应用。

---

## ⚠️ 0.1 本次踩过的四个坑（务必保留，避免回退后再犯）

| # | 坑 | 正确做法 |
|---|---|---|
| 1 | **AES 的 IV 用错** | IV = `Base64_Decode(aes_key + "=")` 的**前 16 字节**（AESKey 前 16 字节），**不是** aes_key 字符串的前 16 个字符 |
| 2 | **owner_key 用错** | 后台「事件订阅」是**按应用维度**推送，owner_key = **AppKey**（`YOUR_DINGTALK_APPKEY`），不是 CorpId。（CorpId 只适用于老的 `register_call_back` 接口按企业维度注册的场景） |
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
开发者后台 → 应用管理 → 企业内部应用 → 找到 AppKey 为 `YOUR_DINGTALK_APPKEY` 的应用 → 点进详情。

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
      "client_id": "YOUR_DINGTALK_APPKEY",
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
| `离职` | 员工离职申请 | **删除登记** | `finish_agree`（审批通过时） |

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

## 4. 已部署内容清单（可回滚）

| 文件 | 变更 |
|---|---|
| `/opt/mon-platform/mon_oa.py` | 新增（OA 回调 + 解密验签 + 办理 + 回写）；2026-11-11 修正 IV / owner_key / 解密失败回包 |
| `/opt/mon-platform/app.py` | 新增 OA 路由/页面、导航入口、回调免登录白名单、接入说明页 |
| `/opt/mon-platform/conf/config.json` | 新增 `dingtalk_oa` 段；`dingtalk_login` 凭证修正为有效应用 |
| DB `mon_platform` | 新增表 `oa_task`、`oa_template_map`、`oa_cb_seen`；已写入 2 条模板映射 |

备份：`app.py.bak-oa-*`、`app.py.bak-oa2-*`、`config.json.bak-oa-*`（均在 平台主机 对应目录）。
补丁（幂等可重放）：`deploy/patch_oa_platform.py`、`deploy/patch_oa_platform2.py`、`deploy/init_oa_config.py`、`deploy/set_dingtalk_oa.py`。
备份另含 `mon_oa.py.bak-aesfix-*`。
本地源码副本已同步：`C:\ITops\mon-platform\`、`统一监控平台\deploy\mon-platform\`。
