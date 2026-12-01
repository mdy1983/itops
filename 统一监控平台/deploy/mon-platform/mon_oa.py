# -*- coding: utf-8 -*-
"""钉钉 OA 审批 → MAC 地址登记 + 交换机配置 自动办理。

设计要点
--------
1. **回调端点只做验签/解密/落库并立即返回**，耗时动作（拉审批详情、写库、改交换机）
   放到后台线程，避免钉钉回调超时重试风暴。
2. **表单字段自动识别**（按组件名关键词 + 值特征），同时支持在
   ``oa_template_map`` 表里显式指定字段名，显式优先。
3. **动作判定**：模板映射显式配置优先；否则按模板名/标题关键词推断
   （含「离职」→ 删除；含「网络接入/设备接入」→ 新增；含「变更/修改」→ 修改）。
4. **回写**：① 平台 ``oa_task`` 表 + ``/oa`` 页面（交换机是否修改成功一目了然）；
   ② 钉钉审批单评论（需应用开通 ``Workflow.Instance.Write``）；
   ③ 机器人 webhook 群消息（降级通道，配置了才发）。
"""

import base64
import hashlib
import json
import os
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(BASE_DIR, "conf", "config.json")

MAC_REGIONS = ("无线", "A区有线", "B区有线", "C区有线")
MAC_FIELDS = ("name", "dept", "post", "dev_type", "region", "vlan", "note")

# --------------------------------------------------------------------------
# 只关心的审批模板（白名单）
# --------------------------------------------------------------------------
# 钉钉事件订阅默认会把**所有**审批模板的事件都推过来（实测 32 个模板，
# 近 7 天 1000+ 条无关事件：差旅费报销/请假/用印/福利费…），
# 既浪费钉钉推送配额，又在平台 oa_task 表里堆 800+ 条 skipped 噪音。
#
# 平台侧在这里做一道**白名单过滤**：不在名单里的模板直接丢弃（不落库、不办理）。
# 名单可按 processCode 或标题关键词配置，见 conf/config.json → dingtalk_oa：
#   "process_allowlist": ["PROC-5983B25-...", "PROC-A7DEA5F9-..."]
#   "title_allowlist":  ["个人设备网络接入申请", "离职交接"]
# ⚠ 留空 = 不限制（保持旧行为，接收全部模板）；但生产建议显式配置。
#
# 钉钉侧还可以进一步收紧：开发者后台 →「事件与回调」→「事件订阅」→
# 「订阅设置」里按 processCode 精确订阅（见 /oa/setup 页面）。
DEFAULT_PROCESS_ALLOWLIST = (
    # 个人设备网络接入申请
    "PROC-5983B25E-0C13-451B-BEB0-B52FD52EB6E2",
    # 离职交接
    "PROC-A7DEA5F9-E3F5-440B-9A68-550BA99992D9",
)
DEFAULT_TITLE_ALLOWLIST = ("个人设备网络接入申请", "离职交接")


def _allowlist():
    """取「关心的审批模板」白名单：返回 (processCode 集合, 标题关键词列表)。"""
    oa = (_cfg().get("dingtalk_oa") or {})
    pcs = oa.get("process_allowlist")
    if pcs is None:
        pcs = list(DEFAULT_PROCESS_ALLOWLIST)
    elif isinstance(pcs, str):
        pcs = [x.strip() for x in pcs.split(",") if x.strip()]
    titles = oa.get("title_allowlist")
    if titles is None:
        titles = list(DEFAULT_TITLE_ALLOWLIST)
    elif isinstance(titles, str):
        titles = [x.strip() for x in titles.split(",") if x.strip()]
    return set(str(x).strip().upper() for x in pcs if str(x).strip()), \
        [str(x).strip() for x in titles if str(x).strip()]


def event_allowed(evt: dict):
    """这条审批事件是不是我们关心的模板？返回 (bool, 原因)。

    白名单为空 → 一律放行（保持旧行为）。
    """
    pcs, titles = _allowlist()
    if not pcs and not titles:
        return True, "未配置白名单，放行全部模板"
    ev = evt or {}
    pc = str(ev.get("processCode") or "").strip().upper()
    title = str(ev.get("title") or "")
    if pc and pc in pcs:
        return True, "processCode 命中白名单 %s" % pc
    for kw in titles:
        if kw and (kw in title or kw in pc):
            return True, "标题命中白名单「%s」" % kw
    return False, "非目标模板（pc=%s title=%s），已丢弃" % (pc[:46] or "-", title[:46] or "-")

# 表单组件名 → 平台字段 的关键词规则（按顺序匹配，先命中先占）
FIELD_RULES = (
    ("mac", ("mac地址", "mac", "mac码", "物理地址", "设备mac", "网卡mac")),
    ("name", ("使用人", "登记人", "员工姓名", "姓名", "申请人", "使用者", "用户")),
    ("dept", ("部门", "所属部门", "所在部门", "单位")),
    ("post", ("岗位", "职位", "职务")),
    ("dev_type", ("设备类型", "设备类别", "类型", "终端类型", "设备")),
    ("region", ("区域", "接入区域", "所属区域", "网络区域", "接入点", "接入方式")),
    ("vlan", ("vlan",)),
    ("note", ("备注", "说明", "原因", "事由", "用途", "描述")),
)

# 模板名 / 标题关键词 → 动作
ACTION_RULES = (
    ("del", ("离职", "离职申请", "员工离职", "人员离职", "注销", "回收", "解除")),
    ("edit", ("变更", "修改", "调整", "变更申请", "移机", "换机", "续期")),
    ("add", ("网络接入", "设备接入", "个人设备", "接入申请", "入网", "开通")),
)

_MAC_RE = re.compile(r"^[0-9a-fA-F]{12}$")

# ---------------------------------------------------------------- 离职注销动作链
# 每个动作：(step_key, 显示名, 是否已接入)
# 未接入的动作在执行时记为「待接入」，**不伪装成功**。
CHAIN_STEPS = (
    ("mac_registry", "删除 MAC 登记（网络接入）", True),
    ("switch_mac", "撤销交换机 MAC 配置", True),
    ("tencent_cloud", "注销腾讯云账号", False),
    ("jumpserver", "注销 Jumpserver 账号（堡垒机权限）", True),
    ("vpn", "注销 VPN 账号", True),
    ("encrypt_software", "删除加密软件账号", False),
)

CHAIN_STEP_NAMES = {k: n for k, n, _ in CHAIN_STEPS}


# ---------------------------------------------------------------- 基础工具
def _cfg():
    with open(CONF_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def mac_key(raw) -> str:
    """任意 MAC 写法 → 12 位小写 hex；不合格返回空串。"""
    h = re.sub(r"[^0-9a-fA-F]", "", str(raw or "")).lower()
    return h if len(h) == 12 else ""


def mac_dash(key: str) -> str:
    """12 位 hex → xxxx-xxxx-xxxx（交换机命令用，与 mac_sync.mac_dash 一致）。"""
    key = mac_key(key)
    return "-".join(key[i:i + 4] for i in (0, 4, 8)) if key else ""


def mac_fmt(key: str) -> str:
    """12 位 hex → AA:BB:CC:DD:EE:01（平台展示格式，与 app.py 的 mac_fmt 一致）。"""
    key = mac_key(key)
    return ":".join(key[i:i + 2] for i in range(0, 12, 2)).upper() if key else ""


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 数据库
def db():
    import pymysql
    import pymysql.cursors
    c = _cfg()["database"]
    return pymysql.connect(host=c.get("host"), port=int(c.get("port") or 3306),
                           user=c.get("user"), password=c.get("password"),
                           database=c.get("database"), charset="utf8mb4",
                           autocommit=True,
                           cursorclass=pymysql.cursors.DictCursor)


def q(sql, args=None, one=False):
    k = db()
    try:
        with k.cursor() as cur:
            cur.execute(sql, args or ())
            rows = cur.fetchall()
            if one:
                return dict(rows[0]) if rows else None
            return [dict(r) for r in rows]
    finally:
        k.close()


def ex(sql, args=None):
    k = db()
    try:
        with k.cursor() as cur:
            cur.execute(sql, args or ())
            return cur.rowcount
    finally:
        k.close()


def insert_return_id(sql, args=None):
    """INSERT 并返回自增 id。

    注意：LAST_INSERT_ID() 是**连接级**函数，必须与 INSERT 用同一条连接，
    否则新建连接查到的永远是 0。
    """
    k = db()
    try:
        with k.cursor() as cur:
            cur.execute(sql, args or ())
            cur.execute("SELECT LAST_INSERT_ID() AS i")
            row = cur.fetchone()
            return int((row or {}).get("i") or 0)
    finally:
        k.close()


def app_config():
    """app_config 表 → dict（键值均为字符串）。"""
    try:
        rows = q("SELECT k, v FROM app_config")
        return {r["k"]: r["v"] for r in rows}
    except Exception:
        return {}


def ensure_tables():
    """建表（幂等）。"""
    ex("""CREATE TABLE IF NOT EXISTS oa_task (
            id INT AUTO_INCREMENT PRIMARY KEY,
            process_instance_id VARCHAR(128) NOT NULL DEFAULT '',
            process_code VARCHAR(128) NOT NULL DEFAULT '',
            template_name VARCHAR(160) NOT NULL DEFAULT '',
            title VARCHAR(255) NOT NULL DEFAULT '',
            event_type VARCHAR(32) NOT NULL DEFAULT '',
            evt_uid VARCHAR(255) NOT NULL DEFAULT '' COMMENT '事件唯一标识(幂等键)',
            staff_id VARCHAR(64) NOT NULL DEFAULT '',
            staff_name VARCHAR(64) NOT NULL DEFAULT '',
            applicant_id VARCHAR(64) NOT NULL DEFAULT '' COMMENT '申请人userId(originatorUserId)',
            applicant_name VARCHAR(64) NOT NULL DEFAULT '' COMMENT '申请人姓名(注销目标)',
            action VARCHAR(16) NOT NULL DEFAULT '',
            mac VARCHAR(16) NOT NULL DEFAULT '',
            mac_fmt VARCHAR(32) NOT NULL DEFAULT '',
            name VARCHAR(64) NOT NULL DEFAULT '',
            dept VARCHAR(64) NOT NULL DEFAULT '',
            post VARCHAR(64) NOT NULL DEFAULT '',
            dev_type VARCHAR(64) NOT NULL DEFAULT '',
            region VARCHAR(32) NOT NULL DEFAULT '',
            vlan VARCHAR(32) NOT NULL DEFAULT '',
            note VARCHAR(255) NOT NULL DEFAULT '',
            status VARCHAR(16) NOT NULL DEFAULT 'pending',
            sw_ok TINYINT NOT NULL DEFAULT 0,
            sw_text TEXT,
            result_text TEXT,
            raw_json LONGTEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            KEY idx_pid (process_instance_id),
            KEY idx_evt (evt_uid),
            KEY idx_created (created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    # 幂等键 evt_uid + 申请人锚点（幂等键必须在建表时就存在，否则老库没有这列）
    for col, ddl in (("evt_uid", "VARCHAR(255) NOT NULL DEFAULT '' COMMENT '事件唯一标识(幂等键)'"),
                     ("applicant_id", "VARCHAR(64) NOT NULL DEFAULT '' COMMENT '申请人userId'"),
                     ("applicant_name", "VARCHAR(64) NOT NULL DEFAULT '' COMMENT '申请人姓名(注销目标)'")):
        try:
            ex("ALTER TABLE oa_task ADD COLUMN `%s` %s" % (col, ddl))
        except Exception:
            pass
    ex("""CREATE TABLE IF NOT EXISTS oa_cb_seen (
            nonce VARCHAR(96) NOT NULL PRIMARY KEY,
            ts DATETIME DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    ex("""CREATE TABLE IF NOT EXISTS oa_template_map (            id INT AUTO_INCREMENT PRIMARY KEY,
            process_code VARCHAR(128) NOT NULL DEFAULT '',
            title_key VARCHAR(160) NOT NULL DEFAULT '',
            template_name VARCHAR(160) NOT NULL DEFAULT '',
            action VARCHAR(16) NOT NULL DEFAULT 'add',
            trigger_type VARCHAR(32) NOT NULL DEFAULT 'finish_agree',
            mac_field VARCHAR(64) NOT NULL DEFAULT '',
            name_field VARCHAR(64) NOT NULL DEFAULT '',
            dept_field VARCHAR(64) NOT NULL DEFAULT '',
            post_field VARCHAR(64) NOT NULL DEFAULT '',
            dev_type_field VARCHAR(64) NOT NULL DEFAULT '',
            region_field VARCHAR(64) NOT NULL DEFAULT '',
            vlan_field VARCHAR(64) NOT NULL DEFAULT '',
            note_field VARCHAR(64) NOT NULL DEFAULT '',
            enabled TINYINT NOT NULL DEFAULT 1,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            KEY idx_pc (process_code)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    # 模板映射扩展：按审批节点触发（离职交接 → 运维账号注销）
    for col, ddl in (("node_name", "VARCHAR(160) NOT NULL DEFAULT ''"),
                     ("approver", "VARCHAR(64) NOT NULL DEFAULT ''"),
                     ("action_chain", "VARCHAR(255) NOT NULL DEFAULT ''"),
                     ("chain_enabled", "TINYINT NOT NULL DEFAULT 0")):
        try:
            ex("ALTER TABLE oa_template_map ADD COLUMN `%s` %s" % (col, ddl))
        except Exception:
            pass
    # 离职注销动作链明细：逐动作记录执行结果
    ex("""CREATE TABLE IF NOT EXISTS oa_chain_step (
            id INT AUTO_INCREMENT PRIMARY KEY,
            task_id INT NOT NULL DEFAULT 0,
            process_instance_id VARCHAR(128) NOT NULL DEFAULT '',
            step_key VARCHAR(32) NOT NULL DEFAULT '',
            step_name VARCHAR(80) NOT NULL DEFAULT '',
            target VARCHAR(190) NOT NULL DEFAULT '',
            status VARCHAR(16) NOT NULL DEFAULT 'pending',
            detail TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            KEY idx_task (task_id),
            KEY idx_pid (process_instance_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")


# ---------------------------------------------------------------- 钉钉加解密
def _aes_key_bytes(aes_key: str) -> bytes:
    """EncodingAESKey（43 字符）→ 32 字节密钥。

    钉钉规范：AESKey = Base64_Decode(EncodingAESKey + "=")，解码后 32 字节。
    """
    k = (aes_key or "").strip()
    return base64.b64decode(k + "=" * (-len(k) % 4))


def _aes_iv(aes_key: str) -> bytes:
    """IV = AESKey 前 16 字节（钉钉规范，非 EncodingAESKey 字符串前 16 字符）。"""
    return _aes_key_bytes(aes_key)[:16]


def _aes_cbc_decrypt(enc_b64: str, aes_key: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    key = _aes_key_bytes(aes_key)
    iv = _aes_iv(aes_key)
    data = base64.b64decode(enc_b64)
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    out = dec.update(data) + dec.finalize()
    return out


def _aes_cbc_encrypt(raw: bytes, aes_key: str) -> str:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    key = _aes_key_bytes(aes_key)
    iv = _aes_iv(aes_key)
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    out = enc.update(raw) + enc.finalize()
    return base64.b64encode(out).decode()


def _pkcs7_pad(b: bytes, block: int = 32) -> bytes:
    n = block - (len(b) % block)
    return b + bytes([n]) * n


def _pkcs7_unpad(b: bytes) -> bytes:
    if not b:
        return b
    n = b[-1]
    if 0 < n <= 32 and len(b) >= n:
        return b[:-n]
    return b


def sign_sha1(token: str, timestamp: str, nonce: str, encrypt: str) -> str:
    """钉钉事件回调签名：sha1(sorted(token, timestamp, nonce, encrypt) 拼接)。"""
    parts = sorted([str(token or ""), str(timestamp or ""), str(nonce or ""), str(encrypt or "")])
    return hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()


LAST_CORP = {"v": ""}
LAST_OWNER = {"v": ""}


def decrypt_event(enc_b64: str, aes_key: str, token: str, timestamp: str,
                  nonce: str, signature: str):
    """解密+验签事件体。返回 dict。失败抛异常。"""
    if not aes_key:
        raise ValueError("未配置 aes_key（加密模式）")
    plain = _aes_cbc_decrypt(enc_b64, aes_key)
    plain = _pkcs7_unpad(plain)
    if len(plain) < 20:
        raise ValueError("解密结果异常")
    msg_len = struct.unpack(">I", plain[16:20])[0]
    msg = plain[20:20 + msg_len].decode("utf-8")
    corp = plain[20 + msg_len:].decode("utf-8", "replace")
    LAST_CORP["v"] = corp            # 事件体尾部携带的 owner_key（AppKey）
    LAST_OWNER["v"] = corp
    if token:
        want = sign_sha1(token, timestamp, nonce, enc_b64)
        if signature and want != signature:
            raise ValueError("签名校验失败")
    try:
        return json.loads(msg)
    except Exception:
        return {"_raw": msg}


def encrypt_reply(msg: str, aes_key: str, token: str, timestamp: str,
                  nonce: str, corp_id: str = "") -> dict:
    """构造返回给钉钉的加密 success（结构与接收对称）。"""
    body = msg.encode("utf-8")
    raw = os.urandom(16) + struct.pack(">I", len(body)) + body + (corp_id or "").encode("utf-8")
    raw = _pkcs7_pad(raw, 32)
    enc = _aes_cbc_encrypt(raw, aes_key)
    return {"msg_signature": sign_sha1(token, timestamp, nonce, enc),
            "timeStamp": timestamp, "nonce": nonce, "encrypt": enc}


# ---------------------------------------------------------------- 钉钉 API
_TOKENS = {}
_TOK_LOCK = threading.Lock()


def app_token(sec: dict, force=False):
    """取应用 access_token（内存缓存，7200s）。"""
    cid = (sec or {}).get("client_id")
    secr = (sec or {}).get("client_secret")
    if not cid or not secr:
        raise RuntimeError("应用 client_id/client_secret 未配置")
    with _TOK_LOCK:
        hit = _TOKENS.get(cid)
        if hit and hit[1] > time.time() + 120 and not force:
            return hit[0]
    req = urllib.request.Request(
        "https://api.dingtalk.com/v1.0/oauth2/accessToken",
        data=json.dumps({"appKey": cid, "appSecret": secr}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    r = json.loads(urllib.request.urlopen(req, timeout=20).read().decode())
    tk = r.get("accessToken")
    if not tk:
        raise RuntimeError("获取 access_token 失败：%s" % str(r)[:200])
    with _TOK_LOCK:
        _TOKENS[cid] = (tk, time.time() + int(r.get("expireIn") or 7200))
    return tk


def _http(url, body=None, token=None, headers=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    if token:
        h["x-acs-dingtalk-access-token"] = token
    req = urllib.request.Request(url, data=data, headers=h,
                                 method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                return 200, json.loads(raw)
            except Exception:
                return 200, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:600]
    except Exception as e:
        return -1, "%s: %s" % (type(e).__name__, str(e)[:300])


def oa_sec():
    """OA 用的应用凭证：优先 dingtalk_oa，其次 dingtalk_login，最后 bot。"""
    cfg = _cfg()
    for key in ("dingtalk_oa", "dingtalk_login", "bot"):
        sec = cfg.get(key) or {}
        if sec.get("client_id") and sec.get("client_secret"):
            return sec
    raise RuntimeError("未配置可用的钉钉应用凭证")


def fetch_instance(pid: str, originator: str = "", process_code: str = ""):
    """拉审批实例详情。新版优先，旧版兜底。返回 (ok, data)。

    ⚠ 钉钉新版 v1.0/workflow/processInstances 的两个硬性要求（2026-11-16 踩坑）：
      1. **originatorUserId 必填** —— 少了直接 400 MissingoriginatorUserId。
         事件体里就有申请人的 staffId（bpms_instance_change 的 staffId 是申请人；
         bpms_task_change 的 staffId 是当前办理人，申请人要从表单或实例里取），
         所以调用方要把申请人 userId 传进来。
      2. **必须用 GET + query 参数**，用 POST + body 会被判成缺 processCode。
         旧版 topapi/processinstance/get 需要应用开通 qyapi_aflow 权限，
         没开通会返回 errcode=88 sub_code=60011，所以旧版只能当兜底。
    """
    sec = oa_sec()
    try:
        tk = app_token(sec)
    except Exception as e:                                    # noqa: BLE001
        return False, {"error": str(e)}

    # ---- 新版 API：GET + query ----
    if originator:
        qs = {"processInstanceId": pid}
        if originator:
            qs["originatorUserId"] = originator
        if process_code:
            qs["processCode"] = process_code
        url = ("https://api.dingtalk.com/v1.0/workflow/processInstances?"
               + urllib.parse.urlencode(qs))
        c, r = _http(url, None, token=tk)
        if c == 200 and isinstance(r, dict) and not r.get("code"):
            return True, r
        new_err = r
    else:
        # 没有 originator 时仍尝试一次（少数流程可能不需要），带上 processCode 兜底
        url = ("https://api.dingtalk.com/v1.0/workflow/processInstances?"
               + urllib.parse.urlencode({"processInstanceId": pid}))
        c, r = _http(url, None, token=tk)
        if c == 200 and isinstance(r, dict) and not r.get("code"):
            return True, r
        new_err = r
        # 补一版 POST+body（带 processCode）再试
        body = {"processInstanceId": pid}
        if process_code:
            body["processCode"] = process_code
        if originator:
            body["originatorUserId"] = originator
        c2b, r2b = _http("https://api.dingtalk.com/v1.0/workflow/processInstances",
                         body, token=tk)
        if c2b == 200 and isinstance(r2b, dict) and not r2b.get("code"):
            return True, r2b
        new_err = r2b

    # 旧版兜底（topapi 走 query 传 access_token，需要 qyapi_aflow 权限）
    try:
        tk2 = app_token(sec)
    except Exception:
        tk2 = None
    if tk2:
        c2, r2 = _http("https://oapi.dingtalk.com/topapi/processinstance/get?access_token=" + tk2,
                       {"process_instance_id": pid})
        if c2 == 200:
            try:
                j = json.loads(r2) if isinstance(r2, str) else r2
                if isinstance(j, dict) and j.get("errcode") == 0:
                    return True, j
            except Exception:
                pass
        if isinstance(new_err, dict) and new_err.get("code") == "MissingoriginatorUserId":
            return False, {
                "error": "拉取审批详情失败：钉钉新版接口要求 originatorUserId（申请人 userId）",
                "new_api": str(new_err)[:300],
                "hint": "事件里没拿到申请人 userId（bpms_task_change 的 staffId 是办理人，"
                        "不是申请人）；可从审批详情接口按 processCode 查，或让回调带 applicantUserId",
            }
    return False, {"error": "拉取审批详情失败", "new_api": str(new_err)[:300]}


def comment_instance(pid: str, text: str, comment_user_id: str = ""):
    """给审批单加评论（回写处理结果）。"""
    sec = oa_sec()
    try:
        tk = app_token(sec)
    except Exception as e:                                    # noqa: BLE001
        return False, str(e)
    body = {"processInstanceId": pid, "text": text[:1500]}
    if comment_user_id:
        body["commentUserId"] = comment_user_id
    c, r = _http("https://api.dingtalk.com/v1.0/workflow/processInstances/comments",
                 body, token=tk)
    if c == 200 and isinstance(r, dict) and r.get("success"):
        return True, "ok"
    return False, str(r)[:300]


def robot_notify(title: str, text: str):
    """发钉钉群机器人（**唯一的办理结果通知通道**）。

    2026-11-17 用户要求：不在 OA 审批单里写评论，后台办完后只在
    「IT监控巡检告警群」发机器人消息。webhook 取 conf → dingtalk.webhook，
    与巡检告警 alert.webhook_url 同群。
    支持加签（conf → dingtalk.sign_secret）。
    """
    cfg = _cfg()
    dt = cfg.get("dingtalk") or {}
    hook = dt.get("webhook")
    if not hook:
        return False, "未配置 webhook"
    payload = {"msgtype": "markdown", "markdown": {"title": title, "text": text}}
    secret = str(dt.get("sign_secret") or "").strip()
    if secret:
        import base64 as _b64
        import hmac as _hmac
        import hashlib as _hashlib
        import urllib.parse as _up
        ts = str(int(time.time() * 1000))
        sign = _b64.b64encode(
            _hmac.new(secret.encode(),
                      ("%s\n%s" % (ts, secret)).encode(),
                      _hashlib.sha256).digest()).decode()
        hook = hook + ("&" if "?" in hook else "?") + \
            _up.urlencode({"timestamp": ts, "sign": sign})
    try:
        req = urllib.request.Request(hook, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read().decode("utf-8", "replace")
        try:
            jr = json.loads(body)
            if jr.get("errcode") not in (0, None):
                return False, "钉钉返回 errcode=%s %s" % (jr.get("errcode"), str(jr.get("errmsg"))[:120])
        except Exception:
            pass
        return True, body[:200]
    except Exception as e:                                    # noqa: BLE001
        return False, "%s: %s" % (type(e).__name__, str(e)[:200])


# ---------------------------------------------------------------- 表单解析
def _originator_of(evt: dict, pid: str = "") -> str:
    """取审批单的**申请人** userId（钉钉新版详情接口必填）。

    事件字段语义（2026-11-16 实测）：
      * bpms_instance_change 的 staffId = **申请人** ✅
      * bpms_task_change     的 staffId = 当前**办理人**（不是申请人）❌

    所以 task 事件要回查同实例已收到的 instance_change 事件；
    都拿不到时返回空串（fetch_instance 会再走无 originator 的兜底尝试）。
    """
    ev_name = str(evt.get("EventType") or "")
    staff = str(evt.get("staffId") or "").strip()
    if ev_name == "bpms_instance_change" and staff:
        return staff
    # 事件里若直接带了申请人字段，优先用
    for k in ("originatorUserId", "applicantUserId", "originatorid"):
        v = str(evt.get(k) or "").strip()
        if v:
            return v
    # 回查同实例的 instance_change 事件
    if pid:
        row = q("""SELECT raw_json FROM oa_task
                   WHERE process_instance_id=%s AND event_type='bpms_instance_change'
                   ORDER BY id DESC LIMIT 1""", (pid,), one=True)
        if row and row.get("raw_json"):
            try:
                ev2 = json.loads(row["raw_json"])
                st = str(ev2.get("staffId") or "").strip()
                if st:
                    return st
            except Exception:
                pass
    # 兜底：同实例任意事件里 instance_change 的 staffId
    if pid:
        rows = q("""SELECT raw_json FROM oa_task
                     WHERE process_instance_id=%s ORDER BY id ASC LIMIT 20""", (pid,))
        for r in rows or []:
            try:
                ev2 = json.loads(r.get("raw_json") or "{}")
            except Exception:
                continue
            if str(ev2.get("EventType") or "") == "bpms_instance_change":
                st = str(ev2.get("staffId") or "").strip()
                if st:
                    return st
    return ""


def _table_rows(val):
    """解析钉钉明细/表格组件的 value，返回 [[{label,value}, ...], ...]（每行一组）。

    ⚠ 表格组件（TableField）的 value 是 **JSON 字符串**，不是 list/dict：
      '[{"rowValue":[{"label":"MAC地址","value":"96:12:D9:B0:50:9C"},
                      {"label":"设备名称","value":"手机"},
                      {"label":"网络类型","value":"无线网络"}],"rowNumber":"..."}]'
    早期代码只处理 list/dict，字符串直接被跳过 → MAC 字段取不到，
    parse_form 反而把整段 JSON 当成 MAC 值。
    """
    obj = val
    if isinstance(val, str):
        s = val.strip()
        if not s or s[0] not in "[{":
            return []
        try:
            obj = json.loads(s)
        except Exception:
            return []
    if isinstance(obj, dict):
        obj = [obj]
    if not isinstance(obj, list):
        return []
    rows = []
    for row in obj:
        if not isinstance(row, dict):
            continue
        cells = row.get("rowValue")
        if not isinstance(cells, list):
            continue
        parsed = []
        for c in cells:
            if not isinstance(c, dict):
                continue
            v = c.get("value")
            if isinstance(v, dict):
                v = v.get("label") or v.get("text") or v.get("value") or ""
            parsed.append({"label": str(c.get("label") or "").strip(),
                           "value": "" if v is None else str(v).strip(),
                           "key": str(c.get("key") or "")})
        if parsed:
            rows.append(parsed)
    return rows


def _flatten(values):
    """把 formComponentValues 摊平成 [{name, value, ...}]（含表格/明细子组件）。"""
    out = []

    def walk(vals):
        for v in vals or []:
            if not isinstance(v, dict):
                continue
            out.append(v)
            for sub in (v.get("value") or []) if isinstance(v.get("value"), list) else []:
                if isinstance(sub, dict):
                    walk(sub.get("value") if isinstance(sub.get("value"), list) else [])
            # 明细/表格：value 是 dict 形式
            if isinstance(v.get("value"), dict):
                for sub in (v.get("value") or {}).values():
                    if isinstance(sub, list):
                        walk(sub)
            # 明细/表格：value 是 **JSON 字符串**（钉钉新版表格组件）
            if isinstance(v.get("value"), str):
                for row in _table_rows(v.get("value")):
                    for cell in row:
                        out.append({"name": cell.get("label") or "",
                                    "value": cell.get("value") or "",
                                    "_from_table": True,
                                    "_table_name": str(v.get("name") or "")})
    walk(values)
    return out


def _component_text(v) -> str:
    """组件值 → 可读文本（可能是 str / list / dict）。"""
    val = v.get("value") if isinstance(v, dict) else v
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        parts = []
        for it in val:
            if isinstance(it, str):
                parts.append(it)
            elif isinstance(it, dict):
                for k in ("text", "value", "name", "displayName", "label"):
                    if it.get(k):
                        parts.append(str(it[k]))
                        break
        return " ".join(p for p in parts if p).strip()
    if isinstance(val, dict):
        for k in ("text", "value", "name", "displayName", "label"):
            if val.get(k):
                return str(val[k]).strip()
        return json.dumps(val, ensure_ascii=False)
    return str(val)


def parse_form(values, mapping=None):
    """从表单组件中解析出平台字段。mapping 为显式字段名映射（优先）。"""
    comps = _flatten(values)
    mapping = mapping or {}
    res = {}
    used = set()

    # 1) 显式映射
    for fld, key in (("mac", "mac_field"), ("name", "name_field"), ("dept", "dept_field"),
                     ("post", "post_field"), ("dev_type", "dev_type_field"),
                     ("region", "region_field"), ("vlan", "vlan_field"), ("note", "note_field")):
        want = (mapping.get(key) or "").strip()
        if not want:
            continue
        for c in comps:
            cn = str(c.get("name") or "")
            if cn == want or want in cn:
                # 表格父组件（value 是整段 JSON 表格串）不作为取值来源，
                # 真实值在 _flatten 展开出的子组件（name=列标签）里
                if not c.get("_from_table") and _table_rows(c.get("value")):
                    continue
                txt = _component_text(c)
                if txt:
                    res[fld] = txt
                    used.add(id(c))
                    break

    # 2) 关键词自动识别
    for fld, kws in FIELD_RULES:
        if res.get(fld):
            continue
        for c in comps:
            if id(c) in used:
                continue
            cn = str(c.get("name") or "")
            low = cn.lower()
            if any(k in cn or k in low for k in kws):
                # ⚠ 跳过「表格/明细父组件」：它的 name（如「新增MAC地址」）会命中 mac 关键词，
                #    但 value 是整段 JSON 表格串 → 会把 MAC 取成一长串乱码。
                #    表格里的真实单元格已由 _flatten 展开成独立子组件（name=列标签）。
                if not c.get("_from_table") and _table_rows(c.get("value")):
                    continue
                txt = _component_text(c)
                if txt:
                    res[fld] = txt
                    used.add(id(c))
                    break

    # 3) MAC 兜底：任何组件值能解析成 12 位 hex
    if not res.get("mac"):
        for c in comps:
            txt = _component_text(c)
            cand = re.sub(r"[^0-9a-fA-F]", "", txt)
            if len(cand) == 12 and _MAC_RE.match(cand):
                res["mac"] = cand
                used.add(id(c))
                break

    # 4) 区域归一
    reg = (res.get("region") or "").strip()
    for r in MAC_REGIONS:
        if r in reg or reg in ("未分区", "无"):
            reg = r if r in reg else ""
            break
    if reg not in MAC_REGIONS:
        reg = ""
    res["region"] = reg
    return res



def parse_form_rows(values, mapping=None, base=None):
    """解析表格组件里的**所有** MAC 行，返回 [字段dict, ...]。

    背景（2026-12-01 修复）：parse_form() 把表格单元格用 _flatten 摊平后，
    每个字段只取第一个匹配值，因此「新增MAC地址」表格有 2 行时只办第 1 行，
    第 2 行（如有线网络）被静默丢弃 —— 唐春成单就是因此漏办了第二条有线 MAC。

    这里直接对原始 formComponentValues 中找到的表格组件逐行解析：
      · 每行用 FIELD_RULES 按「列标签」识别 mac / dev_type / region / vlan 等
      · 公共字段（申请人、部门、备注）从 base 继承
      · 只保留含合法 MAC 的行
    """
    base = dict(base or {})
    rows_out = []
    # 找所有含表格的组件（value 是 JSON 表格串）
    table_rows = []
    for v in values or []:
        if not isinstance(v, dict):
            continue
        rr = _table_rows(v.get("value"))
        if rr:
            table_rows.extend(rr)
    for cells in table_rows:
        row = dict(base)
        # ⚠ 不能用 id(c) 作已用标记：不同行的临时 dict 可能复用同一个 id，
        #   会导致第2行所有单元格被误判为「已用」→ 全部继承第一行的值。
        used_idx = set()
        # 按 FIELD_RULES 顺序匹配列标签
        for fld, kws in FIELD_RULES:
            for ci, c in enumerate(cells):
                if ci in used_idx:
                    continue
                label = str(c.get("label") or "")
                low = label.lower()
                if any(k in label or k in low for k in kws):
                    val = str(c.get("value") or "").strip()
                    if val:
                        row[fld] = val
                        used_idx.add(ci)
                    break
        # 区域归一（与 parse_form 一致）
        reg = (row.get("region") or "").strip()
        norm = ""
        for r in MAC_REGIONS:            # r 形如 A区有线/B区有线/C区有线/无线
            # 兼容表格里写 "A区"（简写）、"A区有线"（全称）、"有线网络+A区"
            if reg == r or reg in r or r in reg:
                if r == "无线" and "有线" in reg:
                    continue
                norm = r
                break
        # 只有"有线网络"字样但没有区域 → 留空（不能假成功）
        row["region"] = norm
        # 网络类型=无线网络时清空区域（无线不分区）
        dev_net = " ".join(str(c.get("value") or "") for c in cells)
        if "无线" in dev_net and not row.get("vlan"):
            row["region"] = ""
        if row.get("mac"):
            rows_out.append(row)
    return rows_out

def guess_action(text: str) -> str:
    t = str(text or "")
    for act, kws in ACTION_RULES:
        for k in kws:
            if k in t:
                return act
    return "add"


# ---------------------------------------------------------------- 模板映射
def find_mapping(evt):
    """按 processCode / 标题匹配模板映射；找不到返回 None。

    标题关键词匹配时，**更具体（更长）的 title_key 优先**，
    避免「离职」抢在「离职交接」之前命中，导致节点级动作链不触发。
    """
    pc = str(evt.get("processCode") or "")
    title = str(evt.get("title") or "")
    rows = q("SELECT * FROM oa_template_map WHERE enabled=1")
    for r in rows:
        if pc and r["process_code"] and r["process_code"] == pc:
            return r
    hits = []
    for r in rows:
        key = (r["title_key"] or "").strip()
        if key and key in title:
            hits.append((len(key), r))
    if hits:
        # 长的优先；同长度时 chain_enabled 的优先（节点级动作链更具体）
        hits.sort(key=lambda x: (x[0], int(x[1].get("chain_enabled") or 0)), reverse=True)
        return hits[0][1]
    return None


# ---------------------------------------------------------------- 审批节点匹配
def _name_from_title(title: str) -> str:
    """从审批标题里解析出「人名」。

    钉钉审批标题格式：「XXX提交的离职交接」「XXX提交的个人设备网络接入申请」。
    离职交接表单里没有「离职人」字段时，姓名只能从标题里取。
    """
    t = str(title or "").strip()
    if not t:
        return ""
    # 「XXX提交的...」/「XXX的...」
    m = re.match(r"^(.+?)(?:提交的|提交的申请|发起的|的)", t)
    if m:
        nm = m.group(1).strip()
        # 去掉可能的「部门：」前缀
        if "：" in nm or ":" in nm:
            nm = re.split(r"[：:]", nm)[-1].strip()
        if nm and len(nm) <= 20:
            return nm
    return ""


def _task_rows(inst):
    """从审批实例详情里取出任务（节点）列表。兼容多种字段命名与嵌套层级。

    ⚠ 新版 API 的 tasks 在 **result 下**（{"success":true,"result":{...,"tasks":[...]}}），
    只看顶层会取不到 → 节点级匹配（match_node）永远不匹配。
    """
    for holder in (inst, inst.get("result") or {}, inst.get("processInstance") or {}):
        if isinstance(holder, dict):
            for key in ("tasks", "task_list", "taskList", "taskInfos"):
                v = holder.get(key)
                if isinstance(v, list) and v:
                    return v
    return []


def _task_node_name(t):
    """取节点的名称（不同版本字段名不一）。

    ⚠ 钉钉新版 API 的节点名在 **taskGroupName**（如
    「运维账号注销(Jumpserver、Jenkins、数据库、腾讯云账号、堡垒机、跳板机、)公共账号注销(VPN、MAC地址)」），
    早期候选列表里没有它 → 节点名恒为空 → 模板里配的 node_name 永远匹配不上。
    """
    for k in ("taskGroupName", "task_group_name", "groupName", "group_name",
              "nodeName", "node_name", "name", "approveName", "approve_name",
              "title", "taskName", "task_name", "processName"):
        v = t.get(k)
        if v:
            return str(v).strip()
    return ""


def _task_operator_name(t):
    """取节点的实际操作人（审批人）名称。"""
    op = t.get("operator") or t.get("operatorUsers") or t.get("operator1") or {}
    if isinstance(op, list):
        op = op[0] if op else {}
    if isinstance(op, dict):
        for k in ("name", "displayName", "userName", "username"):
            if op.get(k):
                return str(op[k]).strip()
    for k in ("operatorName", "operator_name", "approveUserName", "handlerName"):
        if t.get(k):
            return str(t[k]).strip()
    return ""


def _task_operator_id(t):
    """取节点的实际操作人 userId。"""
    op = t.get("operator") or t.get("operatorUsers") or t.get("operator1") or {}
    if isinstance(op, list):
        op = op[0] if op else {}
    if isinstance(op, dict):
        for k in ("userId", "userid", "staffId"):
            if op.get(k):
                return str(op[k]).strip()
    for k in ("operatorId", "operator_id", "staffId", "userId"):
        if t.get(k):
            return str(t[k]).strip()
    return ""


def _applicant_of(inst, evt=None, pid: str = ""):
    """取审批单的**申请人**（= 需要删除其配置的人），返回 (姓名, userId)。

    ⚠ 语义（2026-11-16 用户明确）：**离职交接单的申请人就是要注销配置的那个人**。
       办理人（各节点审批人）绝不能当成删除目标。

    锚点优先级：
      1. 审批实例元数据 ``originatorUserId`` —— 钉钉给的申请人权威 ID
         （bpms_instance_change 的 staffId 也是申请人；
           bpms_task_change 的 staffId 是**当前办理人**，不能直接用）
      2. 姓名：优先表单里的申请人/离职人字段；
         离职交接表单实测**没有**该字段 → 退回审批标题「XXX提交的离职交接」解析
      3. 都取不到 → 返回空串（调用方必须 fail-closed，绝不猜）
    """
    ev = evt or {}
    originator = ""
    for holder in (inst, inst.get("result") or {}, inst.get("processInstance") or {}):
        if isinstance(holder, dict):
            v = str(holder.get("originatorUserId") or "").strip()
            if v:
                originator = v
                break
    if not originator:
        # 事件体兜底：仅 instance_change 的 staffId 是申请人
        if str(ev.get("EventType") or "") == "bpms_instance_change":
            originator = str(ev.get("staffId") or "").strip()
        if not originator and pid:
            originator = _originator_of(ev, pid)

    title = str(ev.get("title") or "")
    if not title:
        for holder in (inst, inst.get("result") or {}, inst.get("processInstance") or {}):
            if isinstance(holder, dict) and holder.get("title"):
                title = str(holder.get("title"))
                break

    # 姓名：表单里的申请人/离职人字段
    name = ""
    values = []
    for holder in (inst, inst.get("result") or {}, inst.get("processInstance") or {}):
        if isinstance(holder, dict):
            v = holder.get("formComponentValues") or []
            if v:
                values = v
                break
    for kw in ("离职人", "被离职人", "离职员工姓名", "离职人姓名", "离职员工",
               "离职申请人", "申请人姓名", "申请人"):
        for v in _flatten(values):
            if str(v.get("name") or "").strip() == kw:
                txt = _component_text(v)
                if txt:
                    name = txt.strip()
                    break
        if name:
            break
    # 权威优先：若申请人 userId 能在平台账号表里反查到姓名，用它（同名歧义时以它为准）
    if originator:
        try:
            arow = q("SELECT display_name, username FROM mon_user WHERE dingtalk_userid=%s",
                     (originator,), one=True)
        except Exception:
            arow = None
        if arow:
            an = str(arow.get("display_name") or arow.get("username") or "").strip()
            if an:
                name = an
    # 表单没有 → 从审批标题解析（钉钉标题格式：「XXX提交的离职交接」）
    if not name:
        name = _name_from_title(title)
    return name, originator


def _approver_userids(approver: str):
    """把审批人配置解析成「可能的钉钉 userId 集合」。

    节点任务里**只有 userId、没有姓名**（钉钉新版 API 不返回 operator 姓名），
    通讯录接口对这类 userId 返回 404 → 无法反查姓名。
    所以支持两种写法：
      * 直接填钉钉 userId（如 16093007003183511）→ 原样使用
      * 填平台账号名/显示名（如 ``Peter`` / ``萧君``）→ 查 mon_user 的
        ``dingtalk_userid`` 列换算成 userId；该列由账号管理页维护。
    返回 (userids 集合, 是否解析失败)。
    """
    uids = set()
    for raw in (approver or "").split(","):
        tok = str(raw or "").strip()
        if not tok:
            continue
        if tok.isdigit() and len(tok) >= 6:
            uids.add(tok)
            continue
        # 名字 → 平台账号 → dingtalk_userid
        try:
            rows = q("SELECT dingtalk_userid FROM mon_user WHERE username=%s OR display_name=%s",
                     (tok, tok))
        except Exception:
            rows = []
        for r in rows:
            u = str(r.get("dingtalk_userid") or "").strip()
            if u:
                uids.add(u)
    return uids


def _match_node(inst, node_name, approver, evt=None):
    """在审批实例的任务列表里找「指定节点 + 指定审批人 + 已通过」的记录。

    返回 (matched: bool, info: dict)。
    节点名与审批人留空 → 只按「已通过」匹配（任一节点通过即触发）。
    """
    want_node = (node_name or "").strip()
    # approver 可以配「姓名」也可以配「钉钉 userId」，多个候选用逗号分隔。
    # ⚠ 钉钉新版 API 的任务节点里**只有 userId、没有姓名**（operator 字段不存在），
    #   而通讯录接口对这类外部 userId 返回 404（invalidParameter.user.notFound）
    #   → 姓名匹配实际上永远匹配不上，必须支持用 userId 配置；
    #   姓名配置则通过平台账号表 mon_user.dingtalk_userid 换算。
    want_users = [x.strip() for x in (approver or "").split(",") if x.strip()]
    want_uids = _approver_userids(approver)
    rows = _task_rows(inst)
    if not rows:
        return False, {"reason": "审批实例详情里没有任务（节点）列表"}

    # 事件里的 taskId（若有）优先定位
    evt_task_id = str((evt or {}).get("taskId") or (evt or {}).get("task_id") or "").strip()

    for t in rows:
        if not isinstance(t, dict):
            continue
        # 节点自身状态
        t_status = str(t.get("status") or t.get("taskStatus") or "").strip().upper()
        t_res = str(t.get("result") or "").strip().lower()
        ev_res = str((evt or {}).get("result") or "").strip().lower()
        tid = str(t.get("taskId") or t.get("id") or "")
        same_task = bool(evt_task_id) and tid == evt_task_id

        # ⚠ 已作废/已撤销的节点**永远不算「已通过」**
        #   （钉钉会给同一节点名建 CANCELED 的空节点，典型如「HR确认离职」）
        if t_status in ("CANCELED", "CANCELLED", "TERMINATED", "INVALID"):
            continue
        # 节点还在 RUNNING：只有「本事件就是它」时才采信事件结果（状态回传有延迟）
        if t_status in ("RUNNING", "START", "PENDING") and not same_task:
            continue
        # 结果：节点自身结果优先；节点自身无结果时才用事件结果
        res = t_res or ev_res
        if res and res not in ("agree", "audit", "redirect"):
            continue
        if not res and t_status not in ("COMPLETED", "FINISHED", "AGREE", "PASSED"):
            continue

        nm = _task_node_name(t)
        if want_node and want_node not in nm:
            continue

        op_id = _task_operator_id(t)
        op_name = _task_operator_name(t)
        if want_users:
            hit = False
            for wu in want_users:
                if wu == op_name or (op_id and wu == op_id):
                    hit = True
                    break
                # 有些模板只存了工号/英文名，做包含匹配兜底
                if op_name and wu in op_name:
                    hit = True
                    break
                # 节点里没有姓名字段时，用 userId 前缀/包含兜底（如配置工号）
                if op_id and wu and (wu in op_id or op_id in wu):
                    hit = True
                    break
            # 姓名配置（Peter）→ 平台账号的钉钉 userId 比对
            if not hit and want_uids and op_id and op_id in want_uids:
                hit = True
            if not hit:
                continue
        if evt_task_id and tid not in ("", evt_task_id):
            continue

        return True, {"node": nm, "operator": op_name or op_id, "operator_id": op_id,
                      "task_id": tid, "result": res}
    return False, {"reason": "没有匹配的节点（节点名=%s 审批人=%s）" % (want_node or "任意", approver or "任意")}


# 旧名保留（兼容可能存在的外部调用方）
match_node = _match_node


# ---------------------------------------------------------------- 业务办理
def _mac_log(op, key, macf, name, summary, pushed, by):
    try:
        ex("INSERT INTO mac_op_log (op, mac, mac_fmt, name, summary, pushed, by_user) "
           "VALUES (%s,%s,%s,%s,%s,%s,%s)",
           (op, key, macf, name or "", (summary or "")[:480], 1 if pushed else 0, (by or "")[:58]))
    except Exception:
        pass


def _audit(kind, target, detail, ok=True, by="钉钉OA"):
    """落 ops_audit（与 app.py 的 _audit 同表同结构）。"""
    try:
        ex("INSERT INTO ops_audit (username, kind, target, detail, ok) "
           "VALUES (%s,%s,%s,%s,%s)",
           (str(by)[:58], kind, str(target)[:190], str(detail)[:60000],
            1 if ok else 0))
    except Exception:
        pass


def _apply_switch(op, key, region_new, region_old="", vlan=""):
    """调用 mac_sync 联动交换机/AC。返回 (ok, text)。"""
    # ⚠ 区域缺失就不要假装成功（2026-11-17 踩过）：
    #   审批表格新增「区域=B区」字段而旧代码没认 → region 空 →
    #   mac_sync 走「区域未分区，跳过」分支但仍返回 ok=True →
    #   oa_task 标 success/sw_ok=1，页面上看着"交换机配置成功"，
    #   实际交换机**一条命令都没下发**。
    #   只在「本次确实要用新区域下发」时拦截；
    #   edit 且区域没变、历史数据本就为空时保持旧行为（不阻断其它字段的编辑）。
    if op == "add" and not str(region_new or "").strip():
        return False, ("区域未解析成功（审批表单里没有可识别的「区域/接入区域」"
                       "或「网络类型」字段），未下发交换机；请在平台 MAC 登记表补区域后重试")
    if op == "edit" and str(region_new or "").strip() != str(region_old or "").strip() \
            and not str(region_new or "").strip():
        return False, "区域变更目标为空，未下发交换机；请在平台 MAC 登记表补区域后重试"
    try:
        import mac_sync
    except Exception as e:                                    # noqa: BLE001
        return False, "无法加载 mac_sync：%s" % e
    try:
        return mac_sync.apply_change(op, key, region_new=region_new,
                                      region_old=region_old,
                                      cf=app_config(), vlan=vlan)
    except Exception as e:                                    # noqa: BLE001
        return False, "执行异常：%s: %s" % (type(e).__name__, str(e)[:200])


# ---------------------------------------------------------------- 离职注销动作链
def _find_user_macs(name):
    """按使用人姓名查出其登记的所有 MAC。"""
    nm = (name or "").strip()
    if not nm:
        return []
    rows = q("""SELECT * FROM mac_registry WHERE name=%s OR names LIKE %s
                ORDER BY region, mac""", (nm, "%" + nm + "%"))
    return rows or []


def _step_update(step_id, status, detail=""):
    try:
        ex("UPDATE oa_chain_step SET status=%s, detail=%s, updated_at=NOW() WHERE id=%s",
           (status, (detail or "")[:60000], step_id))
    except Exception:
        pass


def _step_add(task_id, pid, key, name, target, status, detail):
    try:
        return insert_return_id(
            """INSERT INTO oa_chain_step
                 (task_id, process_instance_id, step_key, step_name, target, status, detail)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (task_id or 0, (pid or "")[:128], key, name, (target or "")[:190],
             status, (detail or "")[:60000]))
    except Exception:
        return 0


def _run_chain_step(step_key, step_name, target_name, mac_rows, pid, task_id, by):
    """执行动作链中的单个动作。返回 (status, detail)。

    status: success / failed / skipped（未接入待人工）/ notfound（无记录）
    """
    if step_key == "mac_registry":
        if not mac_rows:
            return "notfound", "该用户在 MAC 登记表中没有记录，无需删除"
        ok_all = True
        details = []
        for r in mac_rows:
            key = str(r.get("mac") or "")
            macf = str(r.get("mac_fmt") or mac_fmt(key))
            try:
                ex("DELETE FROM mac_registry WHERE mac=%s", (key,))
                _mac_log("del", key, macf, r.get("name"),
                         "离职注销：删除 MAC 登记（%s）" % (by or "钉钉审批"), 0, by)
                details.append("已删除登记 %s（%s，%s）" % (macf, r.get("region") or "-",
                                                          r.get("dept") or "-"))
            except Exception as e:                            # noqa: BLE001
                ok_all = False
                details.append("删除登记 %s 失败：%s" % (macf, str(e)[:120]))
        _audit("mac_del_offboard", target_name, "；".join(details)[:500], ok_all, by)
        return ("success" if ok_all else "failed"), "；".join(details)[:4000]

    if step_key == "switch_mac":
        if not mac_rows:
            return "notfound", "无 MAC 记录，未下发交换机撤销"
        ok_all = True
        details = []
        for r in mac_rows:
            key = str(r.get("mac") or "")
            macf = str(r.get("mac_fmt") or mac_fmt(key))
            ok, txt = _apply_switch("del", key, region_new=str(r.get("region") or ""),
                                    vlan=str(r.get("vlan") or ""))
            details.append("%s %s" % ("✅" if ok else "❌", macf) +
                           ("：" + str(txt)[:200] if txt else ""))
            if not ok:
                ok_all = False
        return ("success" if ok_all else "failed"), "\n".join(details)[:4000]

    if step_key == "vpn":
        # 注销防火墙（H3C SecPath F1000）上的 SSL VPN 用户
        # 匹配规则：按防火墙「描述」列匹配申请人姓名（精确优先，其次包含）
        if not target_name:
            return "notfound", "未取到申请人姓名，未执行 VPN 注销"
        try:
            import mon_vpn
        except Exception as e:                                # noqa: BLE001
            return "skipped", "VPN 模块未就绪（%s），需人工在防火墙处理" % str(e)[:120]
        try:
            matched = mon_vpn.find_by_desc(target_name)
        except Exception as e:                                # noqa: BLE001
            return "failed", "查询防火墙 SSL VPN 用户失败：%s: %s" % (
                type(e).__name__, str(e)[:200])
        if not matched:
            return "notfound", "防火墙 SSL VPN 用户中未找到描述匹配「%s」的用户，无需删除" % target_name
        ok_all = True
        details = []
        for u in matched:
            un = u.get("username") or ""
            ud = u.get("desc") or "-"
            try:
                ok, det = mon_vpn.delete_user(un)
            except Exception as e:                            # noqa: BLE001
                ok, det = False, "%s: %s" % (type(e).__name__, str(e)[:200])
            details.append("%s %s（描述 %s）：%s" % ("✅" if ok else "❌", un, ud, det))
            if not ok:
                ok_all = False
        _audit("vpn_del_offboard", target_name, "；".join(details)[:500], ok_all, by)
        return ("success" if ok_all else "failed"), "\n".join(details)[:4000]

    if step_key == "jumpserver":
        # 注销堡垒机（JumpServer）用户权限：按申请人姓名匹配并删除。
        # ⚠ 只写平台 oa_chain_step / ops_audit，不回写钉钉审批单、不发机器人评论
        #   （2026-11-23 用户要求：办理结果一律不写进钉钉流程）。
        if not target_name:
            return "notfound", "未取到申请人姓名，未操作堡垒机"
        try:
            import mon_jumpserver
        except Exception as e:                            # noqa: BLE001
            return "skipped", "堡垒机模块未就绪（%s），需人工处理" % str(e)[:120]
        try:
            status, detail = mon_jumpserver.revoke_user_by_name(target_name)
        except Exception as e:                            # noqa: BLE001
            return "failed", "堡垒机权限注销失败：%s: %s" % (type(e).__name__, str(e)[:200])
        _audit("jumpserver_del_offboard", target_name, detail[:500],
               status in ("success", "notfound"), by)
        return status, detail

    # ---- 以下为预留动作：尚未接入真实接口，明确标记「待人工」，不伪装成功 ----
    return "skipped", "「%s」尚未接入自动接口（目标：%s），需人工在对应系统处理" % (
        step_name, target_name or "申请人")


def run_offboard_chain(target_name, pid, task_id, by, chain_keys=None):
    """执行离职注销动作链。返回 (ok, steps列表)。"""
    mac_rows = _find_user_macs(target_name)
    steps = []
    for key, name, _wired in CHAIN_STEPS:
        if chain_keys and key not in chain_keys:
            continue
        status, detail = _run_chain_step(key, name, target_name, mac_rows, pid, task_id, by)
        sid = _step_add(task_id, pid, key, name, target_name, status, detail)
        steps.append({"key": key, "name": name, "status": status, "detail": detail, "id": sid})

    critical = [s for s in steps if s["key"] in ("mac_registry", "switch_mac")]
    failed = [s for s in steps if s["status"] == "failed"]
    ok = (not failed) and bool(critical)
    summary = "；".join("%s %s" % (s["name"], {
        "success": "成功", "failed": "失败", "skipped": "待人工",
        "notfound": "无记录", "pending": "待执行"}.get(s["status"], s["status"]))
        for s in steps)
    _audit("offboard_chain", target_name, summary[:500], ok, by)
    return ok, steps


def _chain_markdown(steps, title, target_name):
    """动作链结果的机器人/评论 markdown。"""
    lines = ["**离职账号注销执行结果**", ""]
    lines.append("- **审批**：%s" % title)
    lines.append("- **申请人**：%s" % (target_name or "-"))
    lines.append("")
    lines.append("| 动作 | 结果 | 说明 |")
    lines.append("|---|---|---|")
    mark = {"success": "✅ 成功", "failed": "❌ 失败", "skipped": "⏭ 待人工",
            "notfound": "－ 无记录", "pending": "⏳ 待执行"}
    for s in steps:
        d = (s.get("detail") or "").replace("\n", " ").replace("|", "/")[:160]
        lines.append("| %s | %s | %s |" % (s["name"], mark.get(s["status"], s["status"]), d))
    return "\n".join(lines)


def _vlan_by_dept(dept: str) -> str:
    """按部门给有线网络分配 VLAN（2026-11-17 用户规则）。

    · 开发部（含"开发一部/开发二部/低代码组"等下属单位）→ 150
    · 其他部门、部门取不到                              → 149

    部门字符串来自钉钉实例元数据 originatorDeptName，实测格式：
      "开发部-开发一部-低代码1组"
      "开发部-开发二部-前端二组"
    判断只看**顶级部门**（第一段），只要它是「开发部」就用 150；
    形如「开放平台部」「研发部」都不算（避免误伤）。
    """
    d = str(dept or "").strip()
    if not d or d.lower() in ("none", "null", "无"):
        return "149"
    # 取顶级部门：兼容 - – — / ／ 等分隔符
    top = re.split(r"[-–—/／]", d, 1)[0].strip()
    return "150" if top == "开发部" else "149"


def _register_or_update(action, f, by, source_note):
    """把解析出的表单写入 mac_registry 并联动交换机。返回 (ok, text, macfmt)。"""
    key = mac_key(f.get("mac"))
    if not key:
        return False, "表单中未识别到合法 MAC 地址", ""
    macf = mac_fmt(key)
    name = (f.get("name") or "").strip() or by
    dept = (f.get("dept") or "").strip()
    post = (f.get("post") or "").strip()
    dev_type = (f.get("dev_type") or "").strip()
    region = f.get("region") if f.get("region") in MAC_REGIONS else ""
    vlan = (f.get("vlan") or "").strip()
    note = (f.get("note") or "").strip()[:200]

    # ⚠ 审批表单里通常**没有 VLAN 字段**（实测个人设备网络接入申请只有
    #    MAC/设备名称/网络类型/区域），但 A/B/C 区有线下发必须带 VLAN。
    #   规则（2026-11-17 用户明确）：**有线网络按部门分 VLAN**
    #     · 开发部（含下属各分部/组）→ 150
    #     · 其他部门（含部门取不到）  → 149
    #   无线不涉及 VLAN（走 AC 放行），保持空。
    #   表单若显式给了 VLAN，以表单为准，不覆盖。
    #   部门来源：钉钉实例元数据 originatorDeptName（表单 DepartmentField
    #   恒返回字符串 'None'），process_event 里已 fallback 写进 fields["dept"]。
    if not vlan and region in ("A区有线", "B区有线", "C区有线"):
        vlan = _vlan_by_dept(dept)
        _audit("oa_vlan_by_dept", name,
               "区域=%s 部门=%r → VLAN=%s" % (region, dept, vlan), True, by)

    row = q("SELECT * FROM mac_registry WHERE mac=%s", (key,), one=True)

    if action == "del":
        if not row:
            return True, "MAC %s 未在登记表中，无需删除" % macf, macf
        ex("DELETE FROM mac_registry WHERE mac=%s", (key,))
        ok, txt = _apply_switch("del", key, region_new=str(row.get("region") or ""),
                                vlan=row.get("vlan"))
        _mac_log("del", key, macf, row.get("name"),
                 "钉钉审批自动删除（%s）；配置:%s" % (source_note, txt[:300]), 0, by)
        _audit("mac_del_auto", "%s %s" % (row.get("name"), macf), txt[:300], ok)
        return ok, txt, macf

    if action == "edit":
        if not row:
            # 不存在则按新增处理，保证审批后数据完整
            action = "add"
        else:
            changed = []
            for fld, label in (("name", "使用人"), ("dept", "部门"), ("post", "岗位"),
                               ("dev_type", "设备"), ("region", "区域"), ("vlan", "VLAN")):
                old = str(row.get(fld) or "")
                new = str({"name": name, "dept": dept, "post": post, "dev_type": dev_type,
                           "region": region, "vlan": vlan}.get(fld) or "")
                if old != new:
                    changed.append("%s:%s→%s" % (label, old or "（空）", new or "（空）"))
            old_region = str(row.get("region") or "")
            ex("""UPDATE mac_registry SET name=%s, names=%s, dept=%s, post=%s, dev_type=%s,
                    region=%s, vlan=%s, note=%s, source=%s, conflict=0 WHERE mac=%s""",
               (name, name, dept, post, dev_type, region, vlan, note,
                "钉钉审批", key))
            if region != old_region:
                ok, txt = _apply_switch("edit", key, region_new=region,
                                        region_old=old_region, vlan=vlan)
            else:
                ok, txt = _apply_switch("edit", key, region_new=region,
                                        region_old=old_region, vlan=vlan)
            summary = "；".join(changed) or "无字段变化"
            if changed:
                summary += "；配置:" + txt[:300]
            _mac_log("edit", key, macf, name,
                     "钉钉审批自动修改（%s）；%s" % (source_note, summary), 0, by)
            _audit("mac_edit_auto", "%s %s" % (name, macf), summary[:300], ok)
            return ok, txt, macf

    # add
    if row:
        # 已存在：更新登记人（审批语义为「以本单使用人为准」）
        ex("""UPDATE mac_registry SET name=%s, names=%s, dept=%s, post=%s, dev_type=%s,
                region=%s, vlan=%s, note=%s, source=%s, conflict=0 WHERE mac=%s""",
           (name, name, dept, post, dev_type, region, vlan, note, "钉钉审批", key))
        ok, txt = _apply_switch("edit", key, region_new=region,
                                region_old=str(row.get("region") or ""), vlan=vlan)
        _mac_log("edit", key, macf, name,
                 "钉钉审批自动登记（已存在，更新）；配置:%s" % txt[:300], 0, by)
        _audit("mac_add_auto", "%s %s" % (name, macf), txt[:300], ok)
        return ok, txt, macf

    # 2026-12-01：并发事件线程可能同时 INSERT 同一 MAC → 主键冲突导致整单回滚。
    # 改为 ON DUPLICATE KEY UPDATE：已存在则更新，不再抛异常。
    ex("""INSERT INTO mac_registry
          (mac, mac_fmt, name, names, dept, post, dev_type, region, vlan,
           note, source, conflict)
          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0)
          ON DUPLICATE KEY UPDATE
            mac_fmt=VALUES(mac_fmt), name=VALUES(name), names=VALUES(names),
            dept=VALUES(dept), post=VALUES(post), dev_type=VALUES(dev_type),
            region=VALUES(region), vlan=VALUES(vlan), note=VALUES(note),
            source=VALUES(source), conflict=0""",
       (key, macf, name, name, dept, post, dev_type, region, vlan, note, "钉钉审批"))
    ok, txt = _apply_switch("add", key, region_new=region, vlan=vlan)
    _mac_log("add", key, macf, name,
             "钉钉审批自动新增（%s）；配置:%s" % (source_note, txt[:300]), 0, by)
    _audit("mac_add_auto", "%s %s" % (name, macf), txt[:300], ok)
    return ok, txt, macf


# ---------------------------------------------------------------- 事件处理
def _trigger_ok(evt, mapping):
    """是否满足触发条件。"""
    etype = str(evt.get("type") or "").lower()
    ev_name = str(evt.get("EventType") or "").lower()
    result = str(evt.get("result") or "").lower()
    want = str((mapping or {}).get("trigger_type") or "finish_agree").lower()

    # 任务节点事件（bpms_task_change）：type=finish 表示该节点完成
    if ev_name == "bpms_task_change" or (mapping or {}).get("chain_enabled"):
        # ⚠ 2026-11-18 修复：**start 事件一律不办理**。
        #   实测叶龙单 10:46 发起时推送审批人节点的 start 事件，
        #   因为 result 为空字符串命中了下面的白名单 → 当场就操作了交换机，
        #   而真正该操作的「办理人」节点 11:42 才点完。
        #   业务上只有「节点办完」才该触发，start 没有业务意义。
        if etype not in ("finish", "agree"):
            return False
        if want in ("finish_agree", "finish", "node", "any", "all"):
            return result in ("agree", "audit", "redirect", "")
        return True

    if want in ("start", "any", "all"):
        return etype == "start" or etype == "finish"
    if want == "finish":
        return etype == "finish"
    if want == "finish_agree":
        return etype == "finish" and result in ("agree", "")
    return etype == "finish"


def process_event(evt: dict):
    """处理一条审批事件（后台线程调用）。返回结果 dict。"""
    ensure_tables()

    # ---- 白名单过滤（第二道防线：防止其它入口绕过回调直接调用）----
    allowed, why = event_allowed(evt)
    if not allowed:
        _audit("oa_event_filtered", str((evt or {}).get("processCode") or "")[:64] or "-",
               why, True)
        return {"ok": True, "skipped": True, "msg": why}

    etype = str(evt.get("type") or evt.get("EventType") or "")
    pid = str(evt.get("processInstanceId") or evt.get("process_instance_id") or "")
    pc = str(evt.get("processCode") or "")
    title = str(evt.get("title") or "")
    staff_id = str(evt.get("staffId") or evt.get("userId") or "")
    result = str(evt.get("result") or "")

    mp = find_mapping(evt)
    mapping = mp or {}
    tmpl_name = (mapping.get("template_name") or "").strip() or title
    ev_name = str(evt.get("EventType") or "")
    is_task_event = (ev_name == "bpms_task_change") or (etype == "finish" and evt.get("taskId"))

    # 节点级触发：模板映射里配了 node_name → 需要按「节点+审批人」匹配
    node_name = str(mapping.get("node_name") or "").strip()
    chain_enabled = int(mapping.get("chain_enabled") or 0)
    approver = str(mapping.get("approver") or "").strip()

    # 先落一条 pending 记录，便于页面立即看到事件
    evt_task_id = str(evt.get("taskId") or evt.get("task_id") or "").strip()
    evt_uid = "%s|%s|%s|%s:%s" % (pid, (ev_name or etype), evt_task_id, etype, result)
    task_id = insert_return_id(
        """INSERT INTO oa_task (process_instance_id, process_code, template_name, title,
            event_type, evt_uid, staff_id, action, status, raw_json)
          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s)""",
        (pid, pc, tmpl_name[:160], title[:255], (ev_name or etype)[:32], evt_uid[:255],
         staff_id, (mapping.get("action") or guess_action(title))[:16],
         json.dumps(evt, ensure_ascii=False)[:60000]))

    # 业务幂等
    # ⚠⚠ 2026-11-16 修复（原实现是 **(pid, event_type) 去重，方向完全错了）：
    #   一个审批单会推送**多条同类型事件** —— 每个节点一条 bpms_task_change，
    #   外加 bpms_instance_change 的 start / finish。
    #   原逻辑只要同类型里出现一条 success/skipped，后续**全部**被判
    #   「重复事件（上次处理状态 skipped），已跳过」→ 离职注销动作链
    #   **永远不会被触发**（实测陈新贵单：17:13 首条 skipped，17:50 起全部 skipped；
    #   而 instance_change 的 finish 事件也被 start 那条挡住）。
    #   现在改成：
    #     · 动作链 → 用 oa_chain_step 判定「该审批单是否已执行过」（真正的业务幂等）
    #     · 其它动作 → 按「事件唯一标识」去重（pid + 事件类型 + 节点 taskId + 阶段/结果）
    #       钉钉重试推送**同一条**事件时标识不变 → 仍然只处理一次。
    if pid and chain_enabled:
        ran = q("SELECT id, status FROM oa_chain_step WHERE process_instance_id=%s "
                "ORDER BY id LIMIT 1", (pid,), one=True)
        if ran:
            msg = ("该审批单的离职注销动作链已于此前执行过（chain_step id=%s，状态 %s），"
                   "不重复执行" % (ran.get("id"), ran.get("status")))
            ex("UPDATE oa_task SET status='skipped', result_text=%s, updated_at=NOW() WHERE id=%s",
               (msg, task_id))
            _audit("oa_dup_skip", pid, msg, True)
            return {"ok": True, "skipped": True, "msg": msg}
    elif pid and evt_uid:
        dup = q("SELECT id, status FROM oa_task WHERE process_instance_id=%s AND evt_uid=%s "
                "AND status IN ('success','skipped') ORDER BY id DESC LIMIT 1",
                (pid, evt_uid), one=True)
        if dup:
            msg = "重复事件（上次处理状态 %s），已跳过" % dup.get("status")
            ex("UPDATE oa_task SET status='skipped', result_text=%s, updated_at=NOW() "
               "WHERE id=%s", (msg, task_id))
            _audit("oa_dup_skip", pid, msg, True)
            return {"ok": True, "skipped": True, "msg": msg}

    # ⚠ 2026-11-18 用户要求：**一个审批单只办理一次、只发一条通知**。
    #   实测叶龙单同一 pid 推了 8 条事件 → 发了 5 条几乎一样的机器人消息
    #   （后面 4 条都是「区域未变化，无需调整交换机配置」的重复办理）。
    #   这里按 pid 判「是否已经成功办理过」，与事件类型/taskId 无关：
    #     · 已 success → 后续所有事件一律跳过（不重复办理、不重复通知）
    #     · 只有 failed/pending → 允许重试（比如首次交换机临时故障）
    #   离职注销由上面的 chain_step 判重，不走这里。
    if pid and not chain_enabled:
        done = q("SELECT id, result_text FROM oa_task WHERE process_instance_id=%s "
                 "AND status='success' AND id<>%s ORDER BY id DESC LIMIT 1",
                 (pid, task_id), one=True)
        if done:
            msg = ("该审批单已于此前办理成功（oa_task id=%s），"
                   "本条事件仅记录，不重复办理、不重复发通知" % done.get("id"))
            ex("UPDATE oa_task SET status='skipped', result_text=%s, updated_at=NOW() WHERE id=%s",
               (msg, task_id))
            _audit("oa_dup_done", pid, msg, True)
            return {"ok": True, "skipped": True, "msg": msg}

    if not _trigger_ok(evt, mapping):
        msg = "事件类型 %s/结果 %s 不满足触发条件，跳过自动办理" % (etype or "-", result or "-")
        ex("UPDATE oa_task SET status='skipped', result_text=%s, updated_at=NOW() WHERE id=%s",
           (msg, task_id))
        return {"ok": True, "skipped": True, "msg": msg}

    # 拉审批详情：新版接口必填 originatorUserId（申请人 userId）
    originator = _originator_of(evt, pid)
    ok, inst = fetch_instance(pid, originator=originator, process_code=pc)
    if not ok:
        err = str(inst.get("error") or "")
        extra = ("；错误详情：%s" % str(inst.get("new_api"))[:200]) if inst.get("new_api") else ""
        ex("UPDATE oa_task SET status='failed', result_text=%s, updated_at=NOW() WHERE id=%s",
           ("拉取审批详情失败：" + err[:300] + extra, task_id))
        return {"ok": False, "msg": err}

    # 表单组件取值。
    # ⚠ 新版 API（v1.0/workflow/processInstances）的返回结构是
    #    {"success":true, "result":{..., "formComponentValues":[...]}}
    #    —— 组件在 **result 下**，不在顶层。早期代码只看顶层 → values 取到空列表 →
    #    解析不出任何字段（表现为「表单中未识别到合法 MAC 地址」）。
    #    这里按「顶层 → result → processInstance」逐层找。
    values = []
    for holder in (inst, inst.get("result") or {}, inst.get("processInstance") or {}):
        if not isinstance(holder, dict):
            continue
        v = (holder.get("formComponentValues") or holder.get("form_component_values")
             or holder.get("formComponentValue") or [])
        if v:
            values = v
            break

    action = (mapping.get("action") or "").strip() or guess_action(title)
    fields = parse_form(values, mapping)
    if not fields.get("mac") and values:
        # 表单里确实没有 MAC 字段 → 记录一条便于排查
        _audit("oa_no_mac", pid,
               "已拉取到 %d 个表单组件但未识别到 MAC：%s"
               % (len(values), ",".join(str(v.get("name") or "") for v in values[:8])[:200]),
               False)

    # ---- 字段兜底：审批实例元数据 + 网络类型 → 区域 ----
    # 实例元数据（originatorDeptName / originatorUserId 等）。
    # ⚠ 新版 API 的元数据在 **result 下**，顶层 inst 只有 {"success":..,"result":{..}}，
    #    直接取第一个非空 holder 会拿到顶层 → 拿不到 originatorDeptName。
    #    这里优先选含 originator* 字段的那一层。
    meta = {}
    holders = [h for h in (inst, inst.get("result") or {},
                           inst.get("processInstance") or {}) if isinstance(h, dict)]
    for h in holders:
        if h.get("originatorDeptName") or h.get("originatorUserId"):
            meta = h
            break
    else:
        for h in holders:
            if h:
                meta = h
                break
    # 审批实例整体状态（新版 API 在 result 下）：COMPLETED / RUNNING / TERMINATED …
    inst_status = ""
    for h in holders:
        v = str(h.get("status") or "").strip().upper()
        if v:
            inst_status = v
            break
    # 部门：表单里的 DepartmentField 可能返回字符串 'None'（取不到具体部门），
    # 真实部门名在实例的 originatorDeptName 里
    if not (fields.get("dept") or "").strip() or (fields.get("dept") or "").strip() in ("None", "null", "无"):
        d = str(meta.get("originatorDeptName") or "").strip()
        if d:
            fields["dept"] = d
    # 岗位：实例里没有就留空
    if not (fields.get("post") or "").strip():
        p = str(meta.get("originatorJobName") or meta.get("originatorTitle") or "").strip()
        if p:
            fields["post"] = p
    # 区域：表格里可能有两类字段，都要认：
    #   ① 「网络类型」= 无线网络 / 有线网络   → 无线直接定「无线」，有线还要看②
    #   ② 「区域」/「接入区域」/「所在区域」= B区 / A区 / C区
    #      （2026-11-17 实测新表单：网络类型=有线网络、区域=B区，
    #        旧代码只看①→ region 空 → "区域未分区，无对应交换机组，跳过"，交换机没下发）
    # 最终 region 必须是 MAC_REGIONS 之一：无线 / A区有线 / B区有线 / C区有线
    if not (fields.get("region") or "").strip():
        flat = list(_flatten(values))
        nettype = ""
        area = ""
        for v in flat:
            vn = str(v.get("name") or "").strip()
            if not nettype and vn in ("网络类型", "接入方式", "网络接入类型"):
                nettype = _component_text(v)
            if not area and vn in ("区域", "接入区域", "所在区域", "网络区域", "办公区域"):
                area = _component_text(v)

        nt = (nettype or "").strip()
        ar = (area or "").strip()
        if "无线" in nt:
            fields["region"] = "无线"
        elif ar:
            # 区域字段直接给出 A/B/C 区 → 与「有线」组合成标准值
            hit = ""
            # 严格匹配「A区」「B区」「C区」（避免 "Building"/"Area" 之类英文误伤）
            m = re.search(r"([ABCabc])\s*区", ar)
            if m:
                hit = m.group(1).upper() + "区有线"
            else:
                for full in ("A区有线", "B区有线", "C区有线"):
                    if full in ar:
                        hit = full
                        break
            if hit:
                fields["region"] = hit
            elif "无线" in ar:
                fields["region"] = "无线"
            else:
                # 区域字段有值但认不出（如 "5楼"）→ 保留原文，交人工核对
                fields["region"] = ar
        elif nt:
            # 没有区域字段，退回旧逻辑：网络类型里若自带 A/B/C 区关键词
            for r in MAC_REGIONS:
                if r in nt:
                    fields["region"] = r
                    break

    staff_name = ""
    for v in _flatten(values):
        if str(v.get("name") or "") in ("姓名", "申请人", "员工姓名"):
            staff_name = _component_text(v)
            if staff_name:
                break
    # 离职单据的清理目标 = **审批单的申请人**（= 要注销其配置的那个人）。
    # ⚠ 语义（2026-11-16 用户明确）：离职交接单的申请人就是要被删除配置的人，
    #   不是「工作交接人」（那是接手他工作的人！更不能是审批人）。
    # ⚠ 钉钉实例元数据里的 originatorUserId 是申请人的**权威锚点**；
    #   姓名则依次取：表单「离职人/申请人」字段 → 审批标题「XXX提交的离职交接」。
    applicant_name, applicant_id = _applicant_of(inst, evt, pid)
    offboard_target = applicant_name
    by = ("钉钉审批:%s" % (applicant_name or staff_name or "OA"))[:58]
    if applicant_name or applicant_id:
        ex("UPDATE oa_task SET applicant_id=%s, applicant_name=%s WHERE id=%s",
           (applicant_id[:64], applicant_name[:64], task_id))

    # ---- 节点级触发：匹配「指定节点 + 指定审批人 + 已通过」 ----
    ninfo = {}
    if node_name or (chain_enabled and is_task_event):
        matched, ninfo = _match_node(inst, node_name, approver, evt)
        if not matched:
            msg = "节点未匹配：%s" % ninfo.get("reason", "")
            ex("UPDATE oa_task SET status='skipped', result_text=%s, updated_at=NOW() WHERE id=%s",
               (msg, task_id))
            _audit("oa_node_no_match", pid, msg, True, by)
            return {"ok": True, "skipped": True, "msg": msg}
        _audit("oa_node_matched", pid,
               "节点=%s 审批人=%s" % (ninfo.get("node"), ninfo.get("operator")), True, by)

    # ---- 离职注销动作链 ----
    if chain_enabled:
        # ⚠ **安全闸门**：必须整个审批实例已完成（COMPLETED）才允许执行注销动作链。
        #   钉钉会在每个节点完成时推送 bpms_task_change 事件，其中「运维账号注销」
        #   节点可能先于其它节点（如 HR 复核）通过 —— 若此时就执行注销，
        #   等于在审批还没走完时就把人踢了（实测：张馨月那条审批状态 RUNNING，
        #   但运维节点已完成且事件已推送到平台）。必须等整体 COMPLETED。
        inst_status = str(inst_status or "").strip().upper()
        if inst_status and inst_status not in ("COMPLETED", "FINISHED", "COMPLETE"):
            msg = ("审批实例状态为 %s（尚未整体完成），暂不执行离职注销动作链；"
                   "待审批走完后由最终完成事件触发" % inst_status)
            ex("UPDATE oa_task SET status='skipped', result_text=%s, updated_at=NOW() WHERE id=%s",
               (msg, task_id))
            _audit("oa_offboard_not_completed", pid, msg, True, by)
            return {"ok": True, "skipped": True, "msg": msg}

        target = (offboard_target or fields.get("name") or staff_name or "").strip()
        if not target:
            # ⚠ 绝不能退回用「审批人」当离职目标 —— 那是运维同事本人，
            #    误用会把审批人的账号全部注销掉！（旧代码这里用 mapping.approver，已移除）
            msg = ("未能确定离职人姓名，离职注销动作链未执行"
                   "（表单无「离职人」字段时从审批标题解析；仍取不到说明审批标题格式异常）")
            ex("UPDATE oa_task SET status='failed', result_text=%s, updated_at=NOW() WHERE id=%s",
               (msg, task_id))
            robot_notify("离职账号注销失败", "❌ **离职账号注销未执行**\n\n- **审批**：%s\n- **原因**：%s"
                         % (title or tmpl_name, msg))
            return {"ok": False, "msg": msg}

        # ⚠⚠ 闸门三：**注销目标绝不能是审批人本人**。
        #   审批人（运维同事）负责点「通过」，他不是被离职的人；
        #   一旦目标取错就会把运维同事自己的 MAC/VPN 账号全部注销。
        #   判据（任一命中即拦截）：
        #     ① 目标姓名 == 审批人配置里的姓名/账号名
        #     ② 申请人的钉钉 userId == 审批节点办理人的 userId（最权威）
        #   ②从匹配到的节点办理人 userId 取（ninfo 在上面已算好）。
        matched_operator_id = str((ninfo or {}).get("operator_id") or "").strip()
        approver_names = set()
        for tok in (approver or "").split(","):
            tok = str(tok or "").strip()
            if tok and not tok.isdigit():
                approver_names.add(tok)
                approver_names.add(tok.lower())
        hit_approver = (target.lower() in approver_names or target in approver_names)
        if not hit_approver and applicant_id and matched_operator_id \
                and applicant_id == matched_operator_id:
            hit_approver = True
        if hit_approver:
            msg = ("注销目标「%s」与节点审批人相同，判定为取值错误，"
                   "离职注销动作链未执行（保护运维账号）" % target)
            ex("UPDATE oa_task SET status='failed', result_text=%s, updated_at=NOW() WHERE id=%s",
               (msg, task_id))
            _audit("oa_offboard_target_is_approver", pid, msg, False, by)
            robot_notify("离职账号注销失败", "❌ **离职账号注销未执行**\n\n- **审批**：%s\n- **原因**：%s"
                         % (title or tmpl_name, msg))
            return {"ok": False, "msg": msg}

        # ⚠ 闸门四：申请人锚点校验。
        #   钉钉给的 originatorUserId 是申请人的权威 ID；
        #   若能从平台账号表查到该 userId 对应的姓名，必须与注销目标一致，
        #   不一致说明目标取错了人（宁可不做，也不能注销错人的账号）。
        if applicant_id:
            try:
                arow = q("SELECT username, display_name FROM mon_user WHERE dingtalk_userid=%s",
                         (applicant_id,), one=True)
            except Exception:
                arow = None
            if arow:
                an = str(arow.get("display_name") or arow.get("username") or "").strip()
                if an and an != target:
                    msg = ("注销目标「%s」与申请人(%s)不一致，判定为取值错误，"
                           "离职注销动作链未执行" % (target, an))
                    ex("UPDATE oa_task SET status='failed', result_text=%s, updated_at=NOW() "
                       "WHERE id=%s", (msg, task_id))
                    _audit("oa_offboard_target_mismatch", pid, msg, False, by)
                    robot_notify("离职账号注销失败",
                                 "❌ **离职账号注销未执行**\n\n- **审批**：%s\n- **原因**：%s"
                                 % (title or tmpl_name, msg))
                    return {"ok": False, "msg": msg}

        chain_keys = [k.strip() for k in str(mapping.get("action_chain") or "").split(",") if k.strip()]
        ok2, steps = run_offboard_chain(target, pid, task_id, by, chain_keys or None)
        md = _chain_markdown(steps, title or tmpl_name, target)
        ex("""UPDATE oa_task SET action='offboard', name=%s, staff_name=%s,
                applicant_id=%s, applicant_name=%s,
                status=%s, sw_ok=%s, sw_text=%s, result_text=%s, updated_at=NOW()
              WHERE id=%s""",
           (target[:64], target[:64], applicant_id[:64], target[:64],
            "success" if ok2 else "failed", 1 if ok2 else 0,
            md[:60000], md[:2000], task_id))

        # ⚠ 2026-11-17 用户要求：**不在审批单里写任何评论**，
        #   只在「IT监控巡检告警群」发机器人消息（唯一办理结果通知通道）。
        notify_ok, notify_err = robot_notify("离职账号注销：%s" % target, md)
        _audit("offboard_notify", target,
               "机器人群通知%s%s" % ("成功" if notify_ok else "失败：",
                                   "" if notify_ok else str(notify_err)[:180]), ok2, by)
        return {"ok": ok2, "target": target, "steps": steps, "notify": notify_ok}

    ok2, sw_txt, macf = _register_or_update(action, fields, by, "%s / %s" % (title[:40], pid[:12]))
    ex("""UPDATE oa_task SET action=%s, mac=%s, mac_fmt=%s, name=%s, dept=%s, post=%s,
            dev_type=%s, region=%s, vlan=%s, note=%s, staff_name=%s,
            status=%s, sw_ok=%s, sw_text=%s, result_text=%s, updated_at=NOW()
          WHERE id=%s""",
       (action[:16], mac_key(fields.get("mac")), macf, fields.get("name") or "",
        fields.get("dept") or "", fields.get("post") or "", fields.get("dev_type") or "",
        fields.get("region") or "", fields.get("vlan") or "", (fields.get("note") or "")[:255],
        staff_name[:64], "success" if ok2 else "failed", 1 if ok2 else 0,
        (sw_txt or "")[:60000], ("交换机配置%s" % ("成功" if ok2 else "失败"))[:2000], task_id))

    line = ("✅ **IT统一运维平台已自动办理**\n\n"
            "- **审批**：%s\n- **操作**：%s\n- **MAC**：%s\n- **使用人**：%s\n"
            "- **交换机配置**：%s\n- **明细**：%s"
            % (title or tmpl_name, {"add": "新增登记", "edit": "修改登记",
                                     "del": "删除登记"}.get(action, action),
               macf or (fields.get("mac") or "-"), fields.get("name") or "-",
               "成功" if ok2 else "失败", (sw_txt or "-")[:400]))
    # ⚠ 2026-11-17：不再往审批单写评论（用户明确要求），
    #   后台办理完成后一律发机器人到「IT监控巡检告警群」。
    notify_ok, notify_err = robot_notify("OA 审批自动办理：%s" % (title or tmpl_name), line)
    ex("UPDATE oa_task SET result_text=%s WHERE id=%s",
       (("交换机配置%s；机器人群通知%s" % ("成功" if ok2 else "失败",
                                       "成功" if notify_ok else "失败(%s)" % str(notify_err)[:120]),
         )[:2000], task_id))
    # ---- 2026-12-01 修复：表格里第2条及以后的 MAC 也要办理 ----
    # parse_form() 只返回第 1 行，早期实现静默丢弃其余行 → 有线网络漏实施。
    try:
        all_rows = parse_form_rows(values, mapping, fields)
        extras = []
        for r in all_rows[1:]:                      # 第 1 行已按原流程办理
            if not mac_key(r.get("mac")):
                continue
            if mac_key(r.get("mac")) == key:        # 跳过已办的那条
                continue
            ok_m, txt_m, macf_m = _register_or_update(
                action, r, by, "%s / %s (表格第%d行)" % (title[:30], pid[:12], len(extras) + 2))
            _audit("mac_add_auto", "%s %s" % (r.get("name") or "", macf_m),
                   ("表格附加行办理%s：%s" % ("成功" if ok_m else "失败", txt_m))[:300], ok_m)
            extras.append("%s %s %s" % (macf_m, r.get("region") or "-",
                                        "✅" if ok_m else "❌"))
        if extras:
            ok2 = ok2 and all("✅" in x for x in extras)
            sw_txt = (sw_txt or "") + "；附加MAC：" + "、".join(extras)
            robot_notify("OA 审批自动办理（附加MAC）：%s" % (title or tmpl_name),
                         "✅ **表格内其余 MAC 已补办**\n\n- **审批**：%s\n- **明细**：%s"
                         % (title or tmpl_name, "、".join(extras)))
    except Exception as _e:                          # noqa: BLE001
        _audit("oa_extra_mac_fail", pid, "%s: %s" % (type(_e).__name__, str(_e)[:200]), False)

    return {"ok": ok2, "mac": macf, "sw": sw_txt, "notify": notify_ok}


def _plain_sign_ok(token, timestamp, nonce, body_text, signature):
    """明文模式签名校验：钉钉口径未完全确定，接受两种常见算法。

    返回 (ok, 算法名)。都不匹配则拒绝（fail-closed），避免任何人伪造审批事件
    触发 MAC 登记与交换机配置变更。
    """
    if not token or not signature:
        return False, "no-token-or-sign"
    t, ts_, nc, raw = str(token), str(timestamp), str(nonce), str(body_text)
    cands = {
        "sha1(sorted)": hashlib.sha1("".join(sorted([t, ts_, nc, raw])).encode()).hexdigest(),
        "sha1(concat)": hashlib.sha1((t + ts_ + nc + raw).encode()).hexdigest(),
    }
    for name, val in cands.items():
        if val == signature:
            return True, name
    return False, "mismatch"


def _seen_nonce(nonce: str) -> bool:
    """nonce 是否首次出现（防重放；不拦截，仅记录）。"""
    if not nonce:
        return True
    try:
        ex("INSERT IGNORE INTO oa_cb_seen (nonce) VALUES (%s)", (nonce[:96],))
        n = q("SELECT COUNT(*) AS c FROM oa_cb_seen WHERE nonce=%s", (nonce[:96],), one=True)
        return int(n["c"]) <= 1
    except Exception:
        return True


def _reply_success(aes_key: str, token: str, timestamp: str, nonce: str,
                   oa: dict, body: dict) -> dict:
    """构造给钉钉的成功回包。

    加密模式下必须返回加密的 success（否则后台保存报"校验返回字段值失败"）。
    owner_key：钉钉规范为「企业内部应用 → AppKey」（后台事件订阅按应用维度推送）。
    解密成功时用事件体尾部携带的 owner_key；解密失败时退回到配置的 AppKey。
    """
    if not (aes_key and isinstance(body, dict) and body.get("encrypt")):
        return {"msg": "success"}
    owner = (LAST_OWNER.get("v") or "").strip()
    if not owner:
        owner = (oa.get("client_id") or oa.get("corp_id") or "").strip()
    try:
        return encrypt_reply("success", aes_key, token, timestamp, nonce, owner)
    except Exception:
        return {"msg": "success"}


def handle_callback(raw_body: bytes, headers: dict, args: dict):
    """钉钉事件回调入口。返回 (http_status, response_body_dict)。"""
    ensure_tables()
    cfg = _cfg()
    oa = cfg.get("dingtalk_oa") or {}
    aes_key = (oa.get("aes_key") or "").strip()
    token = (oa.get("token") or "").strip()

    def g(k):
        v = headers.get(k)
        if v is None:
            v = headers.get(k.lower())
        if v is None:
            v = headers.get(k.upper())
        if v is None:
            v = (args or {}).get(k)
        if v is None:
            v = (args or {}).get(k.lower())
        return v

    timestamp = str(g("timestamp") or "")
    nonce = str(g("nonce") or "")
    signature = str(g("sign") or g("signature") or g("msg_signature") or "")
    body_text = (raw_body or b"").decode("utf-8", "replace")

    try:
        body = json.loads(body_text or "{}")
    except Exception:
        body = {}

    evt = None
    if isinstance(body, dict) and body.get("encrypt"):
        # ---- 加密模式：解密 + 验签 ----
        # 注意：即便解密失败，也必须返回【加密的】success，否则钉钉后台保存时报
        #      "HTTP请求结果校验返回字段值失败"。解密失败只记审计、不执行办理。
        try:
            evt = decrypt_event(body["encrypt"], aes_key, token, timestamp, nonce, signature)
        except Exception as e:                                # noqa: BLE001
            _audit("oa_cb_decrypt_fail", "dingtalk", str(e)[:300], False)
            evt = None
    elif isinstance(body, dict) and body:
        # ---- 明文模式：必须配置 token 且签名匹配，否则拒绝执行 ----
        ok, how = _plain_sign_ok(token, timestamp, nonce, body_text, signature)
        if not ok:
            _audit("oa_cb_plain_sign_fail", "dingtalk",
                   "明文模式签名校验失败(%s)；收到sign=%s" % (how, signature[:64]), False)
            return 200, {"msg": "success"}
        _audit("oa_cb_plain_ok", "dingtalk", "明文签名算法=%s" % how, True)
        evt = body
    else:
        return 200, {"msg": "success"}

    etype = str((evt or {}).get("EventType") or (evt or {}).get("eventType") or "")
    if etype in ("check_url", "check_ur1"):
        return 200, _reply_success(aes_key, token, timestamp, nonce, oa, body)

    # ---- 白名单过滤：只处理「个人设备网络接入申请」「离职交接」两个模板 ----
    # 钉钉默认会把所有审批模板的事件都推过来（32 个模板、近 7 天 1000+ 条噪音），
    # 这里直接丢弃非目标模板：不落库、不办理、也不占用线程。
    if evt:
        ok, why = event_allowed(evt)
        if not ok:
            _audit("oa_cb_filtered", str((evt.get("processCode") or ""))[:64] or "-",
                   why, True)
            return 200, _reply_success(aes_key, token, timestamp, nonce, oa, body)

    if evt:
        _seen_nonce(nonce)
        try:
            t = threading.Thread(target=_safe_process, args=(evt,), daemon=True)
            t.start()
        except Exception as e:                                # noqa: BLE001
            _audit("oa_cb_thread_fail", "dingtalk", str(e)[:300], False)

    # 返回给钉钉：加密模式返回加密 success（owner_key 用 AppKey），明文模式返回明文 success
    return 200, _reply_success(aes_key, token, timestamp, nonce, oa, body)


def _safe_process(evt):
    try:
        process_event(evt)
    except Exception as e:                                    # noqa: BLE001
        _audit("oa_process_fail", "dingtalk", "%s: %s" % (type(e).__name__, str(e)[:300]), False)


# ---------------------------------------------------------------- 自检
if __name__ == "__main__":
    import sys
    ensure_tables()
    print("tables OK")
    print("mac_key:", mac_key("b4:96:91:8e:63:b7"), "| dash:", mac_dash("b496918e63b7"))
    ak = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"
    enc = encrypt_reply("success", ak, "tk", "1700000000", "nc", "corp123")
    back = decrypt_event(enc["encrypt"], ak, "tk", "1700000000", "nc", enc["msg_signature"])
    print("encrypt/decrypt roundtrip:", back)
    assert back.get("_raw") == "success"
    vals = [{"name": "使用人", "value": "张三"}, {"name": "部门", "value": "研发部"},
            {"name": "MAC地址", "value": "b496-918e-63b7"}, {"name": "接入区域", "value": "A区有线"},
            {"name": "VLAN", "value": "149"}, {"name": "备注", "value": "新同事"}]
    print("parse_form:", parse_form(vals))
    print("guess_action(离职申请):", guess_action("员工离职申请"))
    print("guess_action(个人设备网络接入申请):", guess_action("个人设备网络接入申请"))
    print("SELFTEST_OK")
