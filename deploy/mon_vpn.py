# -*- coding: utf-8 -*-
"""mon_vpn.py —— H3C SecPath F1000 防火墙 SSL VPN 用户管理。

设备：SecPath F1000-920-AI（198.51.100.1，Comware 7.1.064）
协议：SSH（paramiko 3.4.1，设备只支持 ssh-rsa，需避免 paramiko 5.x）

CLI 要点（已实测）：
  查看：display current-configuration
        local-user <name> class network
         password cipher $c$3$...
         access-limit 2
         service-type sslvpn
         authorization-attribute user-role network-operator
         identity-group system
         description 陈国良
  新增：system-view
        local-user <name> class network
        description <文本>
        service-type sslvpn
        password simple <明文>
        access-limit 2
        authorization-attribute user-role network-operator
        identity-group system
        quit
        save
  修改：进入视图后改对应项（description / password / access-limit / state）
  删除：system-view
        undo local-user <name> class network
        save
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(BASE_DIR, "conf", "config.json")

DEFAULT_HOST = "198.51.100.1"
DEFAULT_PORT = 22
DEFAULT_USER = "admin"

# ---------------------------------------------------------------- 配置
def _cfg():
    with io.open(CONF_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _vpn_cfg():
    """取防火墙配置段，缺省走默认值。"""
    try:
        c = _cfg().get("vpn_firewall") or {}
    except Exception:
        c = {}
    return {
        "host": c.get("host") or DEFAULT_HOST,
        "port": int(c.get("port") or DEFAULT_PORT),
        "username": c.get("username") or DEFAULT_USER,
        "password": c.get("password") or "",
        "timeout": int(c.get("timeout") or 20),
        "save_config": bool(c.get("save_config", True)),
        "default_access_limit": int(c.get("default_access_limit") or 2),
        "default_group": c.get("default_group") or "system",
        "default_role": c.get("default_role") or "network-operator",
        "description_max": int(c.get("description_max") or 60),
    }


# ---------------------------------------------------------------- 解码
# H3C SecPath F1000（Comware 7.1）的中文是 GBK 编码：
#   · 设备回显/返回的字节是 GBK（如「何梦飞」= bacec3ceb7c90d0）
#   · 发送给设备的命令也必须用 GBK 编码，否则设备按 GBK 解释 UTF-8 字节会存成乱码
# 因此：发送用 GBK；接收逐行「UTF-8 严格 → 失败再 GBK」以兼容混合内容。
def _dec(raw: bytes) -> str:
    """逐行解码，UTF-8 严格优先，失败回退 GB18030（GBK 超集）。"""
    out = []
    for raw_line in raw.split(b"\n"):
        raw_line = raw_line.rstrip(b"\r")
        try:
            out.append(raw_line.decode("utf-8"))
            continue
        except UnicodeDecodeError:
            pass
        try:
            out.append(raw_line.decode("gb18030"))
        except UnicodeDecodeError:
            out.append(raw_line.decode("utf-8", "replace"))
    return "\n".join(out)


def _enc(cmd: str) -> bytes:
    """命令编码：设备只认 GBK。"""
    try:
        return cmd.encode("gb18030")
    except UnicodeEncodeError:
        # 生僻字 GBK 编不了，退回 UTF-8（会乱码但不至于报错）
        return cmd.encode("utf-8", "replace")


# ---------------------------------------------------------------- SSH 会话
class _Session:
    """单个 SSH shell 会话，串行执行命令（设备限制并发 channel）。"""

    def __init__(self, host, port, user, password, timeout=20):
        import paramiko
        self.timeout = timeout
        self.cli = paramiko.SSHClient()
        self.cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.cli.connect(host, username=user, password=password, timeout=timeout,
                         banner_timeout=timeout + 10, auth_timeout=timeout + 5,
                         look_for_keys=False, allow_agent=False)
        self.chan = self.cli.invoke_shell(width=250, height=3000)
        self.chan.settimeout(1.0)
        self._read(2.5)
        self.cmd("screen-length disable", wait=2.0)

    def _read(self, wait=1.5, quiet=0.6):
        buf = b""
        end = time.time() + wait
        while time.time() < end:
            try:
                if self.chan.recv_ready():
                    buf += self.chan.recv(65535)
                    end = time.time() + quiet
                    continue
            except Exception:
                pass
            time.sleep(0.12)
        return _dec(buf)

    def cmd(self, c, wait=1.8):
        self.chan.send(_enc(c + "\n"))
        time.sleep(0.35)
        return self._read(wait)

    def close(self):
        try:
            self.chan.close()
        except Exception:
            pass
        try:
            self.cli.close()
        except Exception:
            pass


def _run_config(cfg, cmd, wait=25.0):
    """执行一条命令并返回原始输出（只读操作用）。"""
    s = _Session(cfg["host"], cfg["port"], cfg["username"], cfg["password"],
                 cfg["timeout"])
    try:
        s.chan.send(_enc(cmd + "\n"))
        time.sleep(0.8)
        return s._read(wait, quiet=1.0)
    finally:
        s.close()


# ---------------------------------------------------------------- 解析
_RE_LOCAL = re.compile(r"^local-user\s+(\S+)\s+class\s+(\S+)\s*$")
_RE_DESC = re.compile(r"^\s*description\s+(.*\S)\s*$")
_RE_SVC = re.compile(r"^\s*service-type\s+(.*\S)\s*$")
_RE_GROUP = re.compile(r"^\s*(?:identity-group|group)\s+(\S+)\s*$")
_RE_ROLE = re.compile(r"^\s*authorization-attribute\s+user-role\s+(\S+)\s*$")
_RE_ACCESS = re.compile(r"^\s*access-limit\s+(\d+)\s*$")
_RE_STATE = re.compile(r"^\s*state\s+(\S+)\s*$")


def parse_users(cfg_text):
    """从 display current-configuration 输出解析本地用户。

    返回 list of dict：
      username, cls, desc, services(list), group, role, access_limit, state
    """
    users = []
    cur = None
    for raw in cfg_text.replace("\r", "\n").split("\n"):
        ln = raw.rstrip()
        if not ln.strip():
            continue
        m = _RE_LOCAL.match(ln.strip())
        if m:
            cur = {"username": m.group(1), "cls": m.group(2), "desc": "",
                   "services": [], "group": "", "role": "", "access_limit": 0,
                   "state": "Active"}
            users.append(cur)
            continue
        if cur is None:
            continue
        s = ln.strip()
        md = _RE_DESC.match(ln)
        if md:
            cur["desc"] = md.group(1).strip()
            continue
        ms = _RE_SVC.match(ln)
        if ms:
            for sv in ms.group(1).split():
                if sv not in cur["services"]:
                    cur["services"].append(sv)
            continue
        mg = _RE_GROUP.match(ln)
        if mg:
            cur["group"] = mg.group(1)
            continue
        mr = _RE_ROLE.match(ln)
        if mr:
            cur["role"] = mr.group(1)
            continue
        ma = _RE_ACCESS.match(ln)
        if ma:
            try:
                cur["access_limit"] = int(ma.group(1))
            except ValueError:
                pass
            continue
        mst = _RE_STATE.match(ln)
        if mst:
            cur["state"] = mst.group(1)
            continue
    return users


def vpn_users(cfg_text):
    """只取 SSL VPN 用户（service-type 含 sslvpn）。"""
    out = []
    for u in parse_users(cfg_text):
        if "sslvpn" in u["services"]:
            out.append(u)
    return out


# ---------------------------------------------------------------- 操作
def _validate_name(name):
    name = (name or "").strip()
    if not name:
        raise ValueError("用户名不能为空")
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.\-@]{0,54}$", name):
        raise ValueError("用户名只能包含字母、数字、下划线、点、中划线、@，且以字母或数字开头（≤55 字符）")
    return name


def _validate_desc(desc, maxlen=60):
    d = (desc or "").strip()
    if len(d) > maxlen:
        raise ValueError("描述过长（最多 %d 字符）" % maxlen)
    if "\n" in d or "\r" in d:
        raise ValueError("描述不能包含换行")
    return d


def list_users():
    """拉取防火墙 SSL VPN 用户列表。返回 list of dict。"""
    cfg = _vpn_cfg()
    if not cfg["password"]:
        raise RuntimeError("未配置防火墙密码（conf/config.json → vpn_firewall.password）")
    txt = _run_config(cfg, "display current-configuration")
    rows = vpn_users(txt)
    for r in rows:
        r["services"] = ",".join(r["services"])
    return rows


def _apply(cfg, cmds, save=True):
    """在系统视图下批量执行配置命令。"""
    s = _Session(cfg["host"], cfg["port"], cfg["username"], cfg["password"],
                 cfg["timeout"])
    out = []
    try:
        s.cmd("system-view")
        for c in cmds:
            out.append((c, s.cmd(c, wait=2.0)))
        if save and cfg["save_config"]:
            s.cmd("save", wait=6.0)
            s.cmd("y", wait=3.0)
        s.cmd("quit")
    finally:
        s.close()
    return out


def _has_error(txt):
    markers = ("Unrecognized command", "Wrong parameter", "Too many parameters",
               "Incomplete command", "Error:", "Failed")
    return any(m in (txt or "") for m in markers)


def add_user(username, password, desc="", access_limit=None, group=None,
              role=None, state="Active"):
    """新增一个 SSL VPN 用户。返回 (ok, detail)。"""
    cfg = _vpn_cfg()
    username = _validate_name(username)
    desc = _validate_desc(desc, cfg["description_max"])
    if not password:
        raise ValueError("密码不能为空")
    al = access_limit if access_limit else cfg["default_access_limit"]
    grp = group or cfg["default_group"]
    rl = role or cfg["default_role"]

    cmds = [
        "local-user %s class network" % username,
        "description %s" % desc,
        "service-type sslvpn",
        "password simple %s" % password,
        "access-limit %d" % int(al),
        "authorization-attribute user-role %s" % rl,
        "identity-group %s" % grp,
        "state %s" % state,
        "quit",
    ]
    outs = _apply(cfg, cmds)
    errs = [(c, t) for c, t in outs if _has_error(t)]
    if errs:
        return False, "；".join("%s → %s" % (c, _short(t)) for c, t in errs)
    return True, "已新增 SSL VPN 用户 %s（描述：%s）" % (username, desc or "-")


def modify_user(username, password=None, desc=None, access_limit=None,
                group=None, role=None, state=None):
    """修改一个 SSL VPN 用户。只传入需要变更的项。"""
    cfg = _vpn_cfg()
    username = _validate_name(username)
    cmds = ["local-user %s class network" % username]
    changed = []
    if desc is not None:
        d = _validate_desc(desc, cfg["description_max"])
        cmds.append("description %s" % d)
        changed.append("描述=%s" % (d or "(清空)"))
    if password:
        cmds.append("password simple %s" % password)
        changed.append("密码=已修改")
    if access_limit:
        cmds.append("access-limit %d" % int(access_limit))
        changed.append("并发数=%d" % int(access_limit))
    if group:
        cmds.append("identity-group %s" % group)
        changed.append("用户组=%s" % group)
    if role:
        cmds.append("authorization-attribute user-role %s" % role)
        changed.append("角色=%s" % role)
    if state:
        cmds.append("state %s" % state)
        changed.append("状态=%s" % state)
    if len(cmds) == 1:
        return False, "没有需要修改的内容"
    cmds.append("quit")
    outs = _apply(cfg, cmds)
    errs = [(c, t) for c, t in outs if _has_error(t)]
    if errs:
        return False, "；".join("%s → %s" % (c, _short(t)) for c, t in errs)
    return True, "已修改 %s：%s" % (username, "、".join(changed))


def delete_user(username):
    """删除一个 SSL VPN 用户（撤销其 SSL VPN 权限）。"""
    cfg = _vpn_cfg()
    username = _validate_name(username)
    cmds = ["undo local-user %s class network" % username]
    outs = _apply(cfg, cmds)
    errs = [(c, t) for c, t in outs if _has_error(t)]
    if errs:
        return False, "；".join("%s → %s" % (c, _short(t)) for c, t in errs)
    return True, "已删除 SSL VPN 用户 %s" % username


def set_state(username, state="Active"):
    """启用/禁用用户（state active / block）。"""
    cfg = _vpn_cfg()
    username = _validate_name(username)
    cmds = ["local-user %s class network" % username,
            "state %s" % state, "quit"]
    outs = _apply(cfg, cmds)
    errs = [(c, t) for c, t in outs if _has_error(t)]
    if errs:
        return False, "；".join("%s → %s" % (c, _short(t)) for c, t in errs)
    return True, "已将 %s 状态置为 %s" % (username, state)


def find_by_desc(name):
    """按「描述」列匹配防火墙用户（用于离职注销）。

    匹配规则：描述去空格后与姓名完全相同 → 优先；
    否则描述包含姓名 → 次之（可能带后缀，如「李阳(员工申请)」）。
    返回 list of dict。
    """
    name = (name or "").strip()
    if not name:
        return []
    users = list_users()
    exact = [u for u in users if (u.get("desc") or "").strip() == name]
    if exact:
        return exact
    fuzzy = [u for u in users if name in (u.get("desc") or "")]
    return fuzzy


def delete_by_desc(name):
    """按描述匹配并删除该用户的 SSL VPN 权限。

    返回 (ok, detail, matched_users)
    """
    name = (name or "").strip()
    if not name:
        return False, "申请人为空，未执行", []
    matched = find_by_desc(name)
    if not matched:
        return True, "防火墙 SSL VPN 用户中未找到描述匹配「%s」的用户，无需删除" % name, []
    results = []
    allok = True
    for u in matched:
        ok, det = delete_user(u["username"])
        results.append("%s（描述 %s）：%s" % (u["username"], u.get("desc") or "-",
                                            det))
        if not ok:
            allok = False
    detail = "已删除 %d 个防火墙 SSL VPN 用户：%s" % (len(matched), "；".join(results))
    return allok, detail, matched


def _short(txt, n=160):
    s = re.sub(r"\s+", " ", (txt or "")).strip()
    # 去掉命令回显
    s = re.sub(r"^.*?\n", "", s) if "\n" in s else s
    return s[:n]


# ---------------------------------------------------------------- 自检
if __name__ == "__main__":
    import sys
    txt = sys.stdin.read() if not sys.stdin.isatty() else ""
    if txt:
        for u in vpn_users(txt):
            print(json.dumps(u, ensure_ascii=False))
    else:
        rows = list_users()
        print("SSL VPN 用户数：%d" % len(rows))
        for r in rows:
            print("  %-16s %-16s grp=%-8s svc=%s" % (r["username"], r["desc"],
                                                      r["group"], r["services"]))
