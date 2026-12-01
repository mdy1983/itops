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
    """按 processCode / 标题匹配模板映射；找不到返回 None。"""
    pc = str(evt.get("processCode") or "")
    title = str(evt.get("title") or "")
    rows = q("SELECT * FROM oa_template_map WHERE enabled=1")
    for r in rows:
        if pc and r["process_code"] and r["process_code"] == pc:
            return r
    for r in rows:
        key = (r["title_key"] or "").strip()
        if key and key in title:
            return r
    return None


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
    etype = str(evt.get("type") or evt.get("EventType") or "").lower()
    result = str(evt.get("result") or "").lower()
    want = str((mapping or {}).get("trigger_type") or "finish_agree").lower()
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
    etype = str(evt.get("type") or "")
    pid = str(evt.get("processInstanceId") or evt.get("process_instance_id") or "")
    pc = str(evt.get("processCode") or "")
    title = str(evt.get("title") or "")
    staff_id = str(evt.get("staffId") or evt.get("userId") or "")
    result = str(evt.get("result") or "")

    mp = find_mapping(evt)
    mapping = mp or {}
    tmpl_name = (mapping.get("template_name") or "").strip() or title

    # 先落一条 pending 记录，便于页面立即看到事件
    task_id = insert_return_id(
        """INSERT INTO oa_task (process_instance_id, process_code, template_name, title,
            event_type, staff_id, action, status, raw_json)
          VALUES (%s,%s,%s,%s,%s,%s,%s,'pending',%s)""",
        (pid, pc, tmpl_name[:160], title[:255], etype, staff_id,
         (mapping.get("action") or guess_action(title))[:16],
         json.dumps(evt, ensure_ascii=False)[:60000]))

    # 业务幂等：同一审批实例 + 同一事件类型已办理过 → 记为跳过（钉钉会重试推送）
    if pid and etype:
        dup = q("SELECT id, status FROM oa_task WHERE process_instance_id=%s "
                "AND event_type=%s AND status IN ('success','skipped') "
                "ORDER BY id DESC LIMIT 1", (pid, etype), one=True)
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
    by = ("钉钉审批:%s" % (staff_name or staff_id or "OA"))[:58]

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
