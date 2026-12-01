# -*- coding: utf-8 -*-
"""MAC 登记联动交换机 / AC 配置。

无线 → AC 192.0.2.251：acl mac 4000 里 permit source-mac 规则
有线 → 按区域下发到该区域全部交换机（并行）：mac-vlan mac-address X vlan 149
查询先行（幂等）：已存在则跳过新增；不存在则跳过删除。
凭据：交换机来自 h3c-monitor devices.json（SSH/Telnet 均支持）；
AC 凭据存 app_config（mac_ac_user / mac_ac_pwd）。
"""
import json
import os
import re
import time
import telnetlib
from concurrent.futures import ThreadPoolExecutor

import mon_cli

AC_IP = "192.0.2.251"

# 内置默认（配置文件缺失/损坏时兜底）。
# ⚠ 真正的配置在 conf/region_switches.json（由「设备管理→交换机→区域分配」页面维护），
#   每次调用现读文件 → 页面改完立即生效，无需重启。
DEFAULT_REGION_SWITCHES = {
    "A区有线": ["198.51.100.15", "198.51.100.16"],
    "B区有线": ["198.51.100.11", "198.51.100.12", "198.51.100.19"],
    "C区有线": ["198.51.100.10", "198.51.100.22", "198.51.100.23"],
}
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REGION_CONF = os.path.join(_BASE_DIR, "conf", "region_switches.json")

# 兼容旧调用方（直接读 REGION_SWITCHES 常量的地方）；实际下发用 get_region_switches()。
REGION_SWITCHES = DEFAULT_REGION_SWITCHES


def get_region_switches() -> dict:
    """读取区域→交换机组配置（每次现读，页面改动立即生效）。

    配置文件格式：{"A区有线": ["198.51.100.15", ...], ...}
    文件不存在 / JSON 损坏 / 结构不对 → 回退内置默认，绝不因配置问题中断下发。
    """
    try:
        with open(REGION_CONF, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return dict(DEFAULT_REGION_SWITCHES)
        out = {}
        for region, ips in d.items():
            if isinstance(ips, list):
                out[region] = [str(x).strip() for x in ips if str(x).strip()]
        return out or dict(DEFAULT_REGION_SWITCHES)
    except Exception:
        return dict(DEFAULT_REGION_SWITCHES)


def mac_dash(key: str) -> str:
    """12 位 hex → xxxx-xxxx-xxxx。"""
    key = re.sub(r"[^0-9a-fA-F]", "", str(key or "")).lower()
    return "-".join(key[i:i + 4] for i in (0, 4, 8)) if len(key) == 12 else ""


def _telnet_run(ip, user, pwd, cmds, timeout=25):
    tn = telnetlib.Telnet(ip, 23, timeout=timeout)
    out = b""

    def drain(t=1.2):
        nonlocal out
        time.sleep(t)
        try:
            out += tn.read_very_eager()
        except Exception:
            pass

    tn.read_until(b"sername:", 10)
    tn.write(user.encode() + b"\n")
    tn.read_until(b"assword:", 10)
    tn.write(pwd.encode() + b"\n")
    drain(1.5)
    tn.write(b"screen-length disable\n")
    drain(0.8)
    for cmd in cmds:
        tn.write(cmd.encode() + b"\n")
        drain(1.3)
    try:
        tn.write(b"quit\n")
        drain(0.3)
        tn.close()
    except Exception:
        pass
    return out.decode("utf-8", "replace")


def _run_dev(ip, user, pwd, cmds, telnet=False, timeout=25):
    if telnet:
        return _telnet_run(ip, user, pwd, cmds, timeout=timeout)
    return mon_cli.run_cli(ip, user, pwd, ["screen-length disable"] + cmds,
                           wait=1.2, timeout=timeout)


def _dev_creds(ip):
    d = mon_cli.device_creds(ip) or {}
    if not d:
        return None
    return (d.get("user") or "", d.get("pwd") or "",
            (d.get("login") or "ssh").lower() == "telnet")


# --------------------------------------------------------------------------
# 无线：AC acl mac 4000
# --------------------------------------------------------------------------
def _ac_cfg(cf):
    return int(cf.get("mac_acl_num") or 4000), cf.get("mac_ac_user") or "", cf.get("mac_ac_pwd") or ""


def _ac_apply(action, dash, cf, results):
    """action ∈ add/del。返回 True=结果符合预期（含幂等跳过）。"""
    acl, user, pwd = _ac_cfg(cf)
    if not user or not pwd:
        results.append("AC(无线): ⚠ 未配置 AC 凭据，跳过")
        return False
    try:
        out = mon_cli.run_cli(AC_IP, user, pwd,
                              ["screen-length disable", "display acl mac %d" % acl],
                              wait=1.2, timeout=25)
    except Exception as e:
        results.append("AC(无线): ❌ %s" % str(e)[:90])
        return False
    exists = dash.lower() in out.lower()
    if action == "add":
        if exists:
            results.append("AC(无线): 已存在，跳过")
            return True
        ids = [int(m) for m in re.findall(r"rule (\d+) ", out)]
        m_deny = re.search(r"rule (\d+) deny\b", out, re.I)
        if m_deny:
            # 有 deny 兜底规则（如 rule 3000 deny）：新 permit 必须插在它前面，
            # 否则永远匹配不到；取 deny 之前最大规则号 + 1
            cap = int(m_deny.group(1))
            pool = [i for i in ids if i < cap]
            rule = (max(pool) + 1) if pool else max(100, cap - 1)
        else:
            rule = (max(ids) + 1) if ids else 100
        try:
            mon_cli.run_cli(AC_IP, user, pwd,
                            ["sys", "acl mac %d" % acl,
                             "rule %d permit source-mac %s ffff-ffff-ffff" % (rule, dash)],
                            wait=1.2, timeout=25)
            results.append("AC(无线): 新增 rule %d 成功" % rule)
            return True
        except Exception as e:
            results.append("AC(无线): ❌ 新增失败 %s" % str(e)[:90])
            return False
    else:
        if not exists:
            results.append("AC(无线): 无此 MAC，跳过删除")
            return True
        m = re.search(r"rule (\d+)[^\n]*%s" % re.escape(dash), out, re.I)
        if not m:
            results.append("AC(无线): 未定位到规则号，跳过删除")
            return False
        try:
            mon_cli.run_cli(AC_IP, user, pwd,
                            ["sys", "acl mac %d" % acl, "undo rule %s" % m.group(1)],
                            wait=1.2, timeout=25)
            results.append("AC(无线): 删除 rule %s 成功" % m.group(1))
            return True
        except Exception as e:
            results.append("AC(无线): ❌ 删除失败 %s" % str(e)[:90])
            return False


# --------------------------------------------------------------------------
# 有线：区域交换机 mac-vlan（区域内并行）
# --------------------------------------------------------------------------
def _sw_apply_one(ip, action, dash, vlan):
    creds = _dev_creds(ip)
    if not creds:
        return "%s: ⚠ 凭据表无此设备，跳过" % ip
    user, pwd, is_telnet = creds
    try:
        out = _run_dev(ip, user, pwd,
                       ["display mac-vlan mac-address %s" % dash], is_telnet)
    except Exception as e:
        return "%s: ❌ %s" % (ip, str(e)[:90])
    # 注意：交互回显会原样包含我们发的命令行（含 MAC），不能只在全文里找；
    # 「包含 MAC 的行 ≥ 2」才说明有表项（1 行 = 仅命令回显）
    exists = len([ln for ln in out.lower().splitlines() if dash in ln]) >= 2
    if action == "add":
        if exists:
            return "%s: 已存在，跳过" % ip
        cmds = ["sys", "mac-vlan mac-address %s vlan %d" % (dash, vlan)]
        verb, want = "新增", True
    else:
        if not exists:
            return "%s: 无此表项，跳过删除" % ip
        # 注意：undo 不带 vlan（H3C 报 Too many parameters）
        cmds = ["sys", "undo mac-vlan mac-address %s" % dash]
        verb, want = "删除", False
    try:
        _run_dev(ip, user, pwd, cmds, is_telnet)
        # 下发后复核：确认表项状态真实变化（命令回显无报错不代表成功）
        out2 = _run_dev(ip, user, pwd,
                        ["display mac-vlan mac-address %s" % dash], is_telnet)
        now = len([ln for ln in out2.lower().splitlines() if dash in ln]) >= 2
        if now == want:
            return "%s: %s 成功（vlan %d）" % (ip, verb, vlan)
        return "%s: ❌ %s后表项状态不符，请手工检查" % (ip, verb)
    except Exception as e:
        return "%s: ❌ %s失败 %s" % (ip, verb, str(e)[:80])


def _sw_apply(action, dash, region, vlan, results):
    ips = get_region_switches().get(region)
    if not ips:
        return False
    with ThreadPoolExecutor(max_workers=len(ips)) as ex:
        for res in ex.map(lambda ip: _sw_apply_one(ip, action, dash, vlan), ips):
            results.append(res)
    return all(("❌" not in r and "⚠" not in r) for r in results)


# --------------------------------------------------------------------------
# 对外入口
# --------------------------------------------------------------------------
def apply_change(op, key, region_new="", region_old="", cf=None, vlan=None):
    """MAC 登记联动配置。op ∈ add/edit/del。

    返回 (ok, text)：ok=全部目标执行成功（或幂等跳过）；text=逐台结果汇总。
    """
    cf = cf or {}
    dash = mac_dash(key)
    if not dash:
        return False, "MAC 无效，未下发"
    # 设备级 vlan 优先；为空才回退全局 mac_wired_vlan，再回退 149
    try:
        vlan = int(vlan if vlan not in (None, "", 0) else cf.get("mac_wired_vlan") or 149)
    except (TypeError, ValueError):
        vlan = 149
    results = []
    ok = True

    def do_target(action, region):
        nonlocal ok
        if region == "无线":
            if not _ac_apply(action, dash, cf, results):
                ok = False
        elif region in get_region_switches():
            if not _sw_apply(action, dash, region, vlan, results):
                ok = False
        else:
            results.append("区域「%s」无对应交换机组，跳过" % (region or "未分区"))

    if op == "add":
        do_target("add", region_new)
    elif op == "del":
        do_target("del", region_new)
    elif op == "edit":
        # 先加新区域，再删旧区域（保证终端不断网）
        if region_new != region_old:
            do_target("add", region_new)
            do_target("del", region_old)
        else:
            results.append("区域未变化，无需调整交换机配置")
    return ok, "；".join(results)
