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
import urllib.request
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(BASE_DIR, "conf", "config.json")

MAC_REGIONS = ("无线", "A区有线", "B区有线", "C区有线")
MAC_FIELDS = ("name", "dept", "post", "dev_type", "region", "vlan", "note")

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
    ("jumpserver", "注销 Jumpserver 账号", False),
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
            staff_id VARCHAR(64) NOT NULL DEFAULT '',
            staff_name VARCHAR(64) NOT NULL DEFAULT '',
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
            KEY idx_created (created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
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


def fetch_instance(pid: str):
    """拉审批实例详情。新版优先，旧版兜底。返回 (ok, data)。"""
    sec = oa_sec()
    try:
        tk = app_token(sec)
    except Exception as e:                                    # noqa: BLE001
        return False, {"error": str(e)}
    c, r = _http("https://api.dingtalk.com/v1.0/workflow/processInstances",
                 {"processInstanceId": pid}, token=tk)
    if c == 200 and isinstance(r, dict) and not r.get("code"):
        return True, r
    # 旧版兜底（topapi 走 query 传 access_token）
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
    return False, {"error": "拉取审批详情失败", "new_api": str(r)[:300]}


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
    """机器人 webhook（降级通知通道）。"""
    cfg = _cfg()
    dt = cfg.get("dingtalk") or {}
    hook = dt.get("webhook")
    if not hook:
        return False, "未配置 webhook"
    payload = {"msgtype": "markdown", "markdown": {"title": title, "text": text}}
    try:
        req = urllib.request.Request(hook, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read().decode("utf-8", "replace")
        return True, body[:200]
    except Exception as e:                                    # noqa: BLE001
        return False, "%s: %s" % (type(e).__name__, str(e)[:200])


# ---------------------------------------------------------------- 表单解析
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
def _task_rows(inst):
    """从审批实例详情里取出任务（节点）列表。兼容多种字段命名。"""
    for holder in (inst, inst.get("processInstance") or {}):
        if isinstance(holder, dict):
            for key in ("tasks", "task_list", "taskList", "taskInfos"):
                v = holder.get(key)
                if isinstance(v, list) and v:
                    return v
    return []


def _task_node_name(t):
    """取节点的名称（不同版本字段名不一）。"""
    for k in ("nodeName", "node_name", "name", "approveName", "approve_name",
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


def match_node(inst, node_name, approver, evt=None):
    """在审批实例的任务列表里找「指定节点 + 指定审批人 + 已通过」的记录。

    返回 (matched: bool, info: dict)。
    节点名与审批人留空 → 只按「已通过」匹配（任一节点通过即触发）。
    """
    want_node = (node_name or "").strip()
    want_user = (approver or "").strip()
    rows = _task_rows(inst)
    if not rows:
        return False, {"reason": "审批实例详情里没有任务（节点）列表"}

    # 事件里的 taskId（若有）优先定位
    evt_task_id = str((evt or {}).get("taskId") or (evt or {}).get("task_id") or "").strip()

    for t in rows:
        if not isinstance(t, dict):
            continue
        # 结果：优先事件 result，其次节点自身 result/status
        res = str((evt or {}).get("result") or t.get("result") or "").strip().lower()
        status = str(t.get("status") or t.get("taskStatus") or "").strip().upper()
        if res and res not in ("agree", "audit", "redirect"):
            continue
        if not res and status and status not in ("COMPLETED", "FINISHED", "AGREE", "PASSED"):
            continue

        nm = _task_node_name(t)
        if want_node and want_node not in nm:
            continue

        op_id = _task_operator_id(t)
        op_name = _task_operator_name(t)
        if want_user:
            hit = (want_user == op_name) or (want_user == op_id)
            if not hit:
                # 有些模板只存了工号/英文名，做包含匹配兜底
                if not (op_name and want_user in op_name):
                    continue
        if evt_task_id and str(t.get("taskId") or t.get("id") or "") not in ("", evt_task_id):
            continue

        return True, {"node": nm, "operator": op_name or op_id, "operator_id": op_id,
                      "task_id": str(t.get("taskId") or t.get("id") or ""), "result": res}
    return False, {"reason": "没有匹配的节点（节点名=%s 审批人=%s）" % (want_node or "任意", want_user or "任意")}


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

    ex("""INSERT INTO mac_registry
          (mac, mac_fmt, name, names, dept, post, dev_type, region, vlan,
           note, source, conflict)
          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0)""",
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
        if etype in ("finish", "start"):
            # 节点级触发由后续 match_node 精确判定节点与审批人，
            # 这里只放行「节点完成且同意」，具体匹配在 process_event 里做。
            if want in ("finish_agree", "finish", "node", "any", "all"):
                return result in ("agree", "audit", "redirect", "")
            return etype == "finish"
        return False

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
    task_id = insert_return_id(
        """INSERT INTO oa_task (process_instance_id, process_code, template_name, title,
            event_type, staff_id, action, status, raw_json)
          VALUES (%s,%s,%s,%s,%s,%s,%s,'pending',%s)""",
        (pid, pc, tmpl_name[:160], title[:255], (ev_name or etype)[:32], staff_id,
         (mapping.get("action") or guess_action(title))[:16],
         json.dumps(evt, ensure_ascii=False)[:60000]))

    # 业务幂等：同一审批实例 + 同一事件类型已办理过 → 记为跳过（钉钉会重试推送）
    dup_key = (pid, (ev_name or etype) or "")
    if pid and dup_key[1]:
        dup = q("SELECT id, status FROM oa_task WHERE process_instance_id=%s "
                "AND event_type=%s AND status IN ('success','skipped') "
                "ORDER BY id DESC LIMIT 1", dup_key, one=True)
        if dup:
            msg = "重复事件（上次处理状态 %s），已跳过" % dup.get("status")
            ex("UPDATE oa_task SET status='skipped', result_text=%s, updated_at=NOW() "
               "WHERE id=%s", (msg, task_id))
            _audit("oa_dup_skip", pid, msg, True)
            return {"ok": True, "skipped": True, "msg": msg}

    if not _trigger_ok(evt, mapping):
        msg = "事件类型 %s/结果 %s 不满足触发条件，跳过自动办理" % (etype or "-", result or "-")
        ex("UPDATE oa_task SET status='skipped', result_text=%s, updated_at=NOW() WHERE id=%s",
           (msg, task_id))
        return {"ok": True, "skipped": True, "msg": msg}

    ok, inst = fetch_instance(pid)
    if not ok:
        ex("UPDATE oa_task SET status='failed', result_text=%s, updated_at=NOW() WHERE id=%s",
           ("拉取审批详情失败：" + str(inst.get("error"))[:300], task_id))
        return {"ok": False, "msg": str(inst.get("error"))}

    values = (inst.get("formComponentValues") or inst.get("form_component_values")
              or inst.get("processInstance", {}).get("formComponentValues") or [])
    if isinstance(inst.get("processInstance"), dict):
        values = inst["processInstance"].get("formComponentValues") or values

    action = (mapping.get("action") or "").strip() or guess_action(title)
    fields = parse_form(values, mapping)

    staff_name = ""
    for v in _flatten(values):
        if str(v.get("name") or "") in ("姓名", "申请人", "员工姓名"):
            staff_name = _component_text(v)
            if staff_name:
                break
    # 离职单据：优先取「申请人/离职人/被离职人」字段作为清理目标，
    # 避免误把「审批人/使用人」当成被注销对象。
    offboard_target = ""
    for kw in ("离职人", "被离职人", "申请人姓名", "离职申请人", "申请人", "离职员工"):
        for v in _flatten(values):
            if str(v.get("name") or "").strip() == kw:
                txt = _component_text(v)
                if txt:
                    offboard_target = txt
                    break
        if offboard_target:
            break
    if not offboard_target:
        offboard_target = staff_name
    by = ("钉钉审批:%s" % (staff_name or staff_id or "OA"))[:58]

    # ---- 节点级触发：匹配「指定节点 + 指定审批人 + 已通过」 ----
    if node_name or (chain_enabled and is_task_event):
        matched, ninfo = match_node(inst, node_name, approver, evt)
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
        target = (offboard_target or fields.get("name") or staff_name or "").strip()
        if not target:
            # 表单里没识别到姓名 → 退回按审批发起人（申请人）处理
            target = (mapping.get("approver") or "").strip()
        if not target:
            msg = "未能确定申请人姓名，离职注销动作链未执行"
            ex("UPDATE oa_task SET status='failed', result_text=%s, updated_at=NOW() WHERE id=%s",
               (msg, task_id))
            robot_notify("离职账号注销失败", "❌ **离职账号注销未执行**\n\n- **审批**：%s\n- **原因**：%s"
                         % (title or tmpl_name, msg))
            return {"ok": False, "msg": msg}

        chain_keys = [k.strip() for k in str(mapping.get("action_chain") or "").split(",") if k.strip()]
        ok2, steps = run_offboard_chain(target, pid, task_id, by, chain_keys or None)
        md = _chain_markdown(steps, title or tmpl_name, target)
        ex("""UPDATE oa_task SET action='offboard', name=%s, staff_name=%s,
                status=%s, sw_ok=%s, sw_text=%s, result_text=%s, updated_at=NOW()
              WHERE id=%s""",
           (target[:64], target[:64], "success" if ok2 else "failed", 1 if ok2 else 0,
            md[:60000], md[:2000], task_id))

        cmt_ok, cmt_err = comment_instance(pid, md, staff_id)
        # 机器人通知：逐项说明做了什么、成功还是失败
        robot_notify("离职账号注销：%s" % target, md)
        _audit("offboard_notify", target,
               "机器人通知已发送；钉钉回写%s" % ("成功" if cmt_ok else "失败"), ok2, by)
        return {"ok": ok2, "target": target, "steps": steps, "comment": cmt_ok}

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
    cmt_ok, cmt_err = comment_instance(pid, line, staff_id)
    ex("UPDATE oa_task SET result_text=%s WHERE id=%s",
       (("交换机配置%s；钉钉回写%s" % ("成功" if ok2 else "失败",
                                     "成功" if cmt_ok else "失败(%s)" % str(cmt_err)[:120]),
         )[:2000], task_id))
    if not cmt_ok:
        robot_notify("OA 审批自动办理：%s" % (title or tmpl_name), line)
    return {"ok": ok2, "mac": macf, "sw": sw_txt, "comment": cmt_ok}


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
