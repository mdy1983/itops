# -*- coding: utf-8 -*-
"""统一监控平台 — 数据采集/清理

用法（systemd 定时调用）：
    python3 collect.py prom     # 交换机 + 服务器：从 Prometheus 同步状态与指标到 MySQL
    python3 collect.py ac       # 空调：读 ac-monitor 全量快照 → MySQL
    python3 collect.py retain   # 7 天保留：清理历史指标/告警/截图文件
    python3 collect.py all      # 依次执行上面三个

设计要点：
  * 交换机/服务器指标仍由 Prometheus 采集（不重复造轮子），本脚本只把「最新状态 + 关键指标」
    落到 MySQL，供统一门户查询与展示；历史曲线保留 7 天。
  * 展厅大屏由本机（192.0.2.170）通过 /api/upload 上报，不在本脚本内。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

import pymysql

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE_DIR)
with open(os.path.join(ROOT, "conf", "config.json"), encoding="utf-8") as fh:
    CFG = json.load(fh)
DB = CFG["database"]
PROM = CFG.get("prometheus", "http://203.0.113.1:9090").rstrip("/")
AC_SNAPSHOT = CFG.get("ac_snapshot", "/opt/ac-monitor/data/last_snapshot.json")
AC_STATE = CFG.get("ac_state", "/opt/ac-monitor/data/alert_state.json")

# ---- 离线告警：连续 N 个采集周期不在线才发（2026-09-24）----
# 一个周期 = mon-collector.timer 的间隔（1 分钟）。之前「一次探测失败就告警」，
# exporter 卡一拍或网络抖动就误报；现在按域配置连续计数：交换机/服务器 2 个，空调 3 个。
DEFAULT_OFFLINE_CYCLES = {"switch": 2, "server": 2, "ac": 3}
OFFLINE_STREAK_DDL = ("""CREATE TABLE IF NOT EXISTS device_offline_streak(
    device_id        INT NOT NULL PRIMARY KEY,
    streak           INT NOT NULL DEFAULT 0,
    first_offline_at DATETIME NULL,
    last_offline_at  DATETIME NULL,
    updated_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
)""")

SHOTS_ROOT = CFG.get("shots_root", "/data/mon-shots")


def conn():
    return pymysql.connect(host=DB["host"], port=int(DB.get("port", 3306)), user=DB["user"],
                           password=DB["password"], database=DB["database"],
                           charset=DB.get("charset", "utf8mb4"), autocommit=True,
                           cursorclass=pymysql.cursors.DictCursor, connect_timeout=6)


def confmap(cur):
    cur.execute("SELECT k, v FROM app_config")
    return {r["k"]: r["v"] for r in cur.fetchall()}


def fnum(m, k, d=0.0):
    try:
        return float(m.get(k, d))
    except Exception:
        return float(d)


def fnum_any(m, keys, d=0.0):
    """按顺序取第一个存在且非空的键——用于「按类型配置 + 兼容旧全局键」。"""
    for k in keys:
        if m.get(k) not in (None, ""):
            return fnum(m, k, d)
    return float(d)


def due(source, default_min=2):
    """按类型的采集间隔节流。

    返回 (是否该采集, 该类型的间隔分钟, 距上次成功采集的分钟数或 None)。
    间隔取 app_config 的 interval_<source>，缺省回退到 collect_interval_minutes。
    """
    with conn() as c, c.cursor() as cur:
        cf = confmap(cur)
        every = max(1, int(fnum_any(cf, ("interval_" + source, "collect_interval_minutes"),
                                    default_min)))
        # exhibition 的 collect_run 同时被采集机逐屏上报写入（note='来自 xxx'），
        # 节流只能看采集器自己写的记录，否则会被上报刷成「刚采集过」而永远跳过。
        cur.execute("""SELECT MAX(finished_at) t FROM collect_run
                       WHERE source=%s AND ok=1
                         AND (source <> 'exhibition'
                              OR note IS NULL OR note NOT LIKE '来自 %%')""", (source,))
        row = cur.fetchone()
        t = row["t"] if row else None
    if not t:
        return True, every, None
    el = (datetime.now() - t).total_seconds() / 60.0
    return (el >= every or el < 0), every, el


def http_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def prom(expr):
    url = f"{PROM}/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    d = http_json(url)
    if d.get("status") != "success":
        raise RuntimeError(f"prometheus error: {d}")
    return d["data"]["result"]


def val(item):
    try:
        return float(item["value"][1])
    except Exception:
        return None


def by_ip(expr, agg="max"):
    """把 Prometheus 结果按 ip 聚合（多实体取最大，哨兵值 65535 过滤）。"""
    out = {}
    for s in prom(expr):
        ip = s["metric"].get("ip") or s["metric"].get("instance", "")
        v = val(s)
        if v is None or v >= 65535:
            continue
        if ip not in out:
            out[ip] = v
        else:
            out[ip] = max(out[ip], v) if agg == "max" else min(out[ip], v)
    return out


def by_ip_sensors(expr):
    """按 (ip, name) 分组取传感器值，不做跨传感器聚合。

    用于逐传感器判定：{ip: {name: value}}，name 取 metric 标签里的 name。
    """
    out = {}
    for s in prom(expr):
        m = s["metric"]
        ip = m.get("ip") or m.get("instance", "")
        nm = m.get("name", "")
        v = val(s)
        if not nm or v is None or v >= 65535:
            continue
        out.setdefault(ip, {})[nm] = v
    return out


def by_ip_sensor_health(expr="bmc_sensor_health"):
    """{ip: [(类型, 传感器名, 健康度)]}（健康度 0=OK 1=Warning 2=Critical）。

    数值/状态全部来自 BMC（iDRAC/iLO/iBMC）官方上报，本函数只做分组。
    """
    out = {}
    for s in prom(expr):
        m = s["metric"]
        ip = m.get("ip") or m.get("instance", "")
        v = val(s)
        if v is None or v >= 65535:
            continue
        out.setdefault(ip, []).append((m.get("type", ""), m.get("name", ""), int(v)))
    return out


def server_verdict(h, disk_bad, vol_bad, t_crit, t_warn, sensors,
                   psu_bad, dimm_bad, cpu_bad):
    """服务器健康判定（纯函数，便于单测）。

    h: 整机健康度 0/1/2；disk_bad/vol_bad: 磁盘/逻辑盘异常数
    t_crit/t_warn: 逐传感器温度超官方阈值文本列表
    sensors: [(类型, 名, 健康度)]；psu_bad/dimm_bad/cpu_bad: 部件异常数
    返回 (status, detail, warn_detail)，status ∈ ok/warn/bad
    """
    # 电池/CMOS 类问题按用户口径（2026-11-09）不算异常，一律归入警告。
    # exporter 目前不采集电池传感器，这里同时兼容将来出现 battery 类型条目。
    def _is_battery(tp, nm):
        s = ("%s %s" % (tp or "", nm or "")).lower()
        return any(w in s for w in ("battery", "cmos", "perc battery",
                                   "raid batt", "电池"))

    s_crit = ["%s[%s]" % (nm, tp or "传感器") for tp, nm, lv in sensors
              if lv >= 2 and not _is_battery(tp, nm)]
    s_warn = ["%s[%s]" % (nm, tp or "传感器") for tp, nm, lv in sensors
              if lv == 1 or (lv >= 2 and _is_battery(tp, nm))]
    bat_crit = ["%s[%s]" % (nm, tp or "传感器") for tp, nm, lv in sensors
                if lv >= 2 and _is_battery(tp, nm)]
    crit = []
    if (dimm_bad or 0) > 0:
        crit.append("内存异常 %d 条" % dimm_bad)
    if (cpu_bad or 0) > 0:
        crit.append("CPU 异常 %d 颗" % cpu_bad)
    if s_crit:
        crit.append("传感器Critical %d 个（%s%s）" % (
            len(s_crit), "、".join(s_crit[:5]), "等" if len(s_crit) > 5 else ""))
    crit += list(t_crit)
    warn = []
    if (psu_bad or 0) > 0 and not any(tp == "power_supply" and lv >= 2
                                      for tp, _, lv in sensors):
        warn.append("电源模块异常 %d 个" % psu_bad)
    if s_warn:
        warn.append("传感器Warning %d 个（%s%s）" % (
            len(s_warn), "、".join(s_warn[:5]), "等" if len(s_warn) > 5 else ""))
    warn += list(t_warn)
    if bat_crit:
        warn.append("电池异常（按警告处理）：%s" % "、".join(bat_crit[:5]))
    if (h is not None and h >= 2) or (disk_bad or 0) > 0 or (vol_bad or 0) > 0 or crit:
        if (disk_bad or 0) > 0 or (vol_bad or 0) > 0:
            detail = "磁盘异常 %d 块，逻辑盘异常 %d 个" % (disk_bad or 0, vol_bad or 0)
        else:
            detail = "；".join(crit) or "整体健康度 Critical"
        # 电池/CMOS 等「未纳管部件」导致的整机汇总 Critical：
        # 所有可采集部件（磁盘/卷/内存/CPU/传感器/温度/电源）都正常时，按警告处理。
        if not crit and (disk_bad or 0) == 0 and (vol_bad or 0) == 0:
            reason = "；".join(warn) or "疑似 CMOS / RAID 电池等未纳管部件"
            return "warn", ("整机健康度 Critical（%s，按警告处理）" % reason), reason
        return "bad", detail, None
    if (h is not None and h == 1) or warn:
        return "warn", ("健康度 Warning" + (("：" + "；".join(warn)) if warn else "")), \
            ("；".join(warn) if warn else "")
    return "ok", "硬件健康", None


# --------------------------------------------------------------------------
# 交换机 + 服务器（Prometheus → MySQL）
# --------------------------------------------------------------------------
def upsert_device(cur, domain, code, name, host, role, location, model="", extra=None, sort=100):
    cur.execute("""SELECT id, source, extra_json FROM device
                   WHERE domain=%s AND code=%s""", (domain, code))
    row = cur.fetchone()
    ej = json.dumps(extra or {}, ensure_ascii=False)
    if row:
        # source='manual'  ：该设备被网页端手工维护过（挪位置/录入接入参数等）
        # name_locked=1    ：网页端改过名称 → 采集器不回写 name（其余字段照常更新）
        # 两种情况采集器都不覆盖 name；manual 时 host/role/location 也不覆盖。
        if (row.get("source") or "auto") == "manual":
            # extra_json 要「合并」而不是覆盖，否则用户在网页录入的
            # community / 登录方式 / 用户名 / 厂商 / 序列号 会被采集器冲掉
            try:
                base = json.loads(row["extra_json"]) if row["extra_json"] else {}
                if not isinstance(base, dict):
                    base = {}
            except Exception:
                base = {}
            base.update({k: v for k, v in (extra or {}).items() if v})
            ej_use = json.dumps(base, ensure_ascii=False)
        else:
            ej_use = ej
        cur.execute("""UPDATE device SET
                         name     = IF(source='manual' OR name_locked=1, name,
                                       COALESCE(NULLIF(%s,''), name)),
                         host     = IF(source='manual', host,     %s),
                         role     = IF(source='manual', role,     COALESCE(NULLIF(%s,''), role)),
                         location = IF(source='manual', location, COALESCE(NULLIF(%s,''), location)),
                         extra_json = %s
                       WHERE id=%s""", (name, host, role, location, ej_use, row["id"]))
        return row["id"]
    cur.execute("""INSERT INTO device (domain, code, name, host, role, location, extra_json, sort_order)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (domain, code, name, host, role, location, ej, sort))
    return cur.lastrowid


def set_status(cur, did, status, text, metrics):
    cur.execute("""INSERT INTO device_status (device_id,status,status_text,metrics_json,last_seen)
                   VALUES (%s,%s,%s,%s,NOW())
                   ON DUPLICATE KEY UPDATE status=VALUES(status), status_text=VALUES(status_text),
                   metrics_json=VALUES(metrics_json), last_seen=VALUES(last_seen)""",
                (did, status, text, json.dumps(metrics, ensure_ascii=False)))


def add_hist(cur, did, metric, value):
    if value is None:
        return
    cur.execute("INSERT INTO metric_history (device_id, metric, value, ts) VALUES (%s,%s,%s,NOW())",
                (did, metric, float(value)))


# --------------------------------------------------------------------------
# 交换机（SNMP → Prometheus → MySQL）；告警阈值按「交换机」类型单独取
# --------------------------------------------------------------------------
def collect_switch():
    t0 = time.time()
    with conn() as c, c.cursor() as cur:
        cf = confmap(cur)
        ensure_offline_streak(cur)
        # 按类型阈值：switch_* 优先，缺省回退到旧全局键，保证升级后行为不变
        cpu_w = fnum_any(cf, ("switch_cpu_warn", "cpu_warn"), 80)
        cpu_c = fnum_any(cf, ("switch_cpu_crit", "cpu_crit"), 95)
        mem_w = fnum_any(cf, ("switch_mem_warn", "mem_warn"), 85)
        mem_c = fnum_any(cf, ("switch_mem_crit", "mem_crit"), 95)
        tmp_w = fnum_any(cf, ("switch_temp_warn", "temp_warn"), 65)
        tmp_c = fnum_any(cf, ("switch_temp_crit", "temp_crit"), 75)
        n_dev = n_err = 0

        if cf.get("switch_enabled", "1") == "1":
            ups = prom("h3c_device_up")
            cpu = by_ip("h3c_cpu_usage_percent")
            mem = by_ip("h3c_mem_usage_percent")
            temp = by_ip("h3c_temperature_celsius")
            # SNMP 响应时间（ms）：设备对探测的应答快慢，设备越忙数值越高
            resp = by_ip("h3c_response_time_ms")
            ports_up = {}
            try:
                for s in prom('count by (ip) (h3c_if_oper_status == 1)'):
                    ports_up[s["metric"].get("ip", "")] = val(s)
            except Exception:
                pass
            ports_all = {}
            try:
                for s in prom('count by (ip) (h3c_if_oper_status)'):
                    ports_all[s["metric"].get("ip", "")] = val(s)
            except Exception:
                pass
            for s in ups:
                m = s["metric"]
                ip = m.get("ip", "")
                up = val(s)
                did = upsert_device(cur, "switch", ip, m.get("hostname") or ip, ip,
                                    m.get("role", ""), m.get("location", ""), m.get("model", ""),
                                    {"model": m.get("model", ""), "hostname": m.get("hostname", "")},
                                    sort=200)
                n_dev += 1
                # 存活标记：本轮 SNMP 探活结果（1=可达 0=不可达）。
                # **离线时也必须写** —— 存活率是「在线次数 / 总次数」，
                # 漏写离线的那一轮会把存活率算成 100%。
                add_hist(cur, did, "alive", 1 if up else 0)
                if not up:
                    _offline(cur, cf, did, "switch", "device_down",
                             f"设备离线（{ip}）", "", text="SNMP 不可达")
                    continue
                # 本轮 SNMP 可达 → 清零连续计数，并解掉可能挂着的离线告警
                _streak_reset(cur, did)
                _resolve_kind(cur, did, "device_down")
                # 注意：此处不要无条件 _resolve —— 那会把本轮的告警先全部解除，
                # 下面状态判断又重建一条，造成「每轮一条」的告警风暴（曾实测 1.5h 涨 44 条）。
                # 解除只应在设备确实恢复正常时发生（见下方 ok 分支）。
                c_, me_, t_ = cpu.get(ip), mem.get(ip), temp.get(ip)
                pu, pa = ports_up.get(ip), ports_all.get(ip)
                r_ms = resp.get(ip)
                mets = {}
                if c_ is not None:
                    mets["CPU%"] = round(c_, 1)
                    add_hist(cur, did, "cpu", c_)
                if me_ is not None:
                    mets["内存%"] = round(me_, 1)
                    add_hist(cur, did, "mem", me_)
                if t_ is not None:
                    mets["温度℃"] = round(t_, 1)
                    add_hist(cur, did, "temp", t_)
                if pu is not None:
                    mets["端口UP"] = f"{int(pu)}/{int(pa) if pa else '?'}"
                    add_hist(cur, did, "ports_up", pu)
                if r_ms is not None:
                    mets["响应ms"] = round(r_ms)
                    add_hist(cur, did, "resp_ms", r_ms)
                bad = (c_ is not None and c_ > cpu_c) or (me_ is not None and me_ > mem_c) \
                    or (t_ is not None and t_ > tmp_c)
                warn = (c_ is not None and c_ > cpu_w) or (me_ is not None and me_ > mem_w) \
                    or (t_ is not None and t_ > tmp_w)
                st = "bad" if bad else ("warn" if warn else "ok")
                set_status(cur, did, st, "CPU/内存/温度" if st != "ok" else "运行正常", mets)
                # 阈值告警：按「交换机」类型配置（switch_cpu_* / switch_mem_* / switch_temp_*）
                if st == "ok":
                    _resolve(cur, did)
                else:
                    ex_parts = []
                    if c_ is not None and c_ > (cpu_c if bad else cpu_w):
                        ex_parts.append("CPU %.1f%%（阈值 %.0f%%）" % (c_, cpu_c if bad else cpu_w))
                    if me_ is not None and me_ > (mem_c if bad else mem_w):
                        ex_parts.append("内存 %.1f%%（阈值 %.0f%%）" % (me_, mem_c if bad else mem_w))
                    if t_ is not None and t_ > (tmp_c if bad else tmp_w):
                        ex_parts.append("温度 %.1f℃（阈值 %.0f℃）" % (t_, tmp_c if bad else tmp_w))
                    detail = "；".join(ex_parts) or "指标超阈值"
                    # 严重与预警用不同 kind，避免在两者之间来回切换时反复建单
                    kind = "threshold_crit" if bad else "threshold_warn"
                    _alert(cur, did, "switch", "critical" if bad else "warning", kind,
                           "交换机指标超阈值", detail)

        cur.execute("""INSERT INTO collect_run (source,started_at,finished_at,ok,devices,errors,note)
                       VALUES ('switch',%s,NOW(),1,%s,%s,%s)""",
                    (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), n_dev, n_err,
                     f"{time.time()-t0:.1f}s"))
    print(f"[switch] 同步 {n_dev} 个交换机，用时 {time.time()-t0:.1f}s")


# --------------------------------------------------------------------------
# 服务器（BMC/Redfish → Prometheus → MySQL）；告警阈值按「服务器」类型单独取
# --------------------------------------------------------------------------
def collect_server():
    t0 = time.time()
    with conn() as c, c.cursor() as cur:
        cf = confmap(cur)
        ensure_offline_streak(cur)
        tmp_w = fnum_any(cf, ("server_temp_warn", "temp_warn"), 65)
        tmp_c = fnum_any(cf, ("server_temp_crit", "temp_crit"), 75)
        w_ratio = fnum_any(cf, ("server_temp_warn_ratio",), 0.97)  # 预警线 = 自身阈值×该比例
        n_dev = n_err = 0

        if cf.get("server_enabled", "1") == "1":
            ups = prom("bmc_up")
            health = by_ip("bmc_health")           # 0 ok / 1 warn / 2 crit
            power_state = by_ip("bmc_power_state")
            watts = by_ip("bmc_power_consumed_watts")
            temp = by_ip("bmc_temperature_celsius")
            temp_s = by_ip_sensors("bmc_temperature_celsius")          # 逐传感器温度
            lim_s = by_ip_sensors("bmc_temperature_limit_critical")    # 传感器自身严重阈值（BMC 导出）
            disk_bad = by_ip("bmc_disk_unhealthy")
            disk_all = by_ip("bmc_disk_count")
            vol_bad = by_ip("bmc_volume_unhealthy")
            sh_sensor = by_ip_sensor_health()            # 逐传感器官方健康状态
            psu_bad = by_ip("bmc_psu_unhealthy")         # 电源模块异常数
            dimm_bad = by_ip("bmc_dimm_unhealthy")       # 内存条异常数
            dimm_all2 = by_ip("bmc_dimm_count")
            cpu_bad = by_ip("bmc_cpu_unhealthy")         # CPU 异常数
            fan_s = by_ip_sensors("bmc_fan_reading")     # 风扇转速
            for s in ups:
                m = s["metric"]
                ip = m.get("ip", "")
                up = val(s)
                did = upsert_device(cur, "server", ip, m.get("host") or ip, ip, m.get("role", ""),
                                    m.get("location", ""), m.get("model", ""),
                                    {"model": m.get("model", ""), "sn": m.get("sn", ""),
                                     "vendor": m.get("vendor", "")}, sort=300)
                n_dev += 1
                if not up:
                    _offline(cur, cf, did, "server", "bmc_down",
                             f"BMC 不可达（{ip}）", "", text="带外管理口不可达")
                    continue
                # 本轮 BMC 可达 → 清零连续计数，并解掉可能挂着的离线告警
                _streak_reset(cur, did)
                _resolve_kind(cur, did, "bmc_down")
                # 同上：此处不做无条件 _resolve，否则每轮都会「先解除再重建」告警
                h, ps = health.get(ip), power_state.get(ip)
                t_, w = temp.get(ip), watts.get(ip)
                db, da, vb = disk_bad.get(ip), disk_all.get(ip), vol_bad.get(ip)
                mets = {}
                if h is not None:
                    mets["健康"] = {0: "OK", 1: "Warning", 2: "Critical"}.get(int(h), h)
                if ps is not None:
                    mets["电源"] = "开机" if ps >= 1 else "关机"
                if w is not None:
                    mets["功耗W"] = round(w)
                    add_hist(cur, did, "power_watts", w)
                if t_ is not None:
                    mets["最高温℃"] = round(t_, 1)
                    add_hist(cur, did, "temp", t_)
                if da is not None:
                    mets["磁盘"] = f"{int(da) - int(db or 0)}/{int(da)}"
                    add_hist(cur, did, "disk_ok", (da or 0) - (db or 0))
                if ps is not None and ps < 1:
                    set_status(cur, did, "bad", "服务器处于关机状态", mets)
                    _alert(cur, did, "server", "critical", "power_off", f"服务器已关机（{ip}）", "")
                    continue
                # —— 部件与传感器（全部以 BMC 官方上报为准）——
                sh_list = sh_sensor.get(ip) or []
                pb = int(psu_bad.get(ip) or 0)
                db2 = int(dimm_bad.get(ip) or 0)
                cb2 = int(cpu_bad.get(ip) or 0)
                fans = fan_s.get(ip) or {}
                n_psu = sum(1 for tp, _, _ in sh_list if tp == "power_supply")
                # 温度逐传感器判定：优先用 BMC 自己导出的严重阈值（与 iDRAC 一致），
                # 无阈值的传感器退回全局 tmp_c/tmp_w；预警线 = 自身阈值的 90%
                tc_breach, tw_breach = [], []
                for nm, tv in (temp_s.get(ip) or {}).items():
                    clim = (lim_s.get(ip) or {}).get(nm)
                    cw = float(clim) if clim else tmp_c
                    ww = cw * w_ratio if clim else tmp_w
                    if tv > cw:
                        tc_breach.append("%s %.0f℃>%.0f℃" % (nm, tv, cw))
                    elif tv > ww:
                        tw_breach.append("%s %.0f℃(上限%.0f℃)" % (nm, tv, cw))
                if fans:
                    mets["风扇"] = "%d 个·最低%dRPM" % (len(fans), round(min(fans.values())))
                if dimm_all2.get(ip) is not None:
                    mets["内存"] = "%d/%d" % (int(dimm_all2[ip] or 0) - db2, int(dimm_all2[ip] or 0))
                if n_psu:
                    mets["电源模块"] = "%d/%d" % (n_psu - pb, n_psu)
                st, detail, wtxt = server_verdict(
                    h, int(db or 0), int(vb or 0), tc_breach, tw_breach,
                    sh_list, pb, db2, cb2)
                if st == "bad":
                    set_status(cur, did, "bad", detail, mets)
                    _alert(cur, did, "server", "critical", "hardware",
                           f"硬件异常：{detail}", detail)
                elif st == "warn":
                    set_status(cur, did, "warn", detail, mets)
                    # 降级为警告后，解掉可能还挂着的旧 hardware critical 告警
                    _resolve_kind(cur, did, "hardware")
                    _alert(cur, did, "server", "warning", "hardware_warn",
                           "硬件告警（Warning）" + (("：" + wtxt) if wtxt else ""),
                           detail=(wtxt or ""))
                else:
                    set_status(cur, did, "ok", "硬件健康", mets)
                    _resolve(cur, did)

        cur.execute("""INSERT INTO collect_run (source,started_at,finished_at,ok,devices,errors,note)
                       VALUES ('server',%s,NOW(),1,%s,%s,%s)""",
                    (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), n_dev, n_err,
                     f"{time.time()-t0:.1f}s"))
    print(f"[server] 同步 {n_dev} 台服务器，用时 {time.time()-t0:.1f}s")


def cleanup_orphan_alerts(cur) -> int:
    """清掉「设备已从台账删除、告警却还挂着」的孤儿记录。

    这类告警永远不会被 _resolve()，会一直显示在告警中心且无法恢复。
    删除设备时（网页删除 / 忽略名单清理）本就会级联删告警，这里是兜底，
    覆盖「设备被别的方式移除」的情况。返回清理条数。
    """
    cur.execute("""SELECT a.id, LEFT(a.title, 60) t FROM alert_event a
                   LEFT JOIN device d ON d.id = a.device_id
                   WHERE d.id IS NULL""")
    rows = cur.fetchall()
    for r in rows:
        print("[alert] 清理孤儿告警 #%s：%s（设备已不存在）" % (r["id"], r["t"]))
    if rows:
        cur.execute("""DELETE a FROM alert_event a
                       LEFT JOIN device d ON d.id = a.device_id
                       WHERE d.id IS NULL""")
    return len(rows)


def ignore_prefixes(cf, domain):
    """忽略名单（名称前缀，逗号分隔）。

    全局键 ignore_name_prefixes + 按类型键 <domain>_ignore_name_prefixes 合并。
    命中的设备：不纳管、不进排行、并从台账里清掉（测试机 / 临时设备常用）。
    """
    raw = ",".join(x for x in ((cf.get("ignore_name_prefixes") or ""),
                               (cf.get(domain + "_ignore_name_prefixes") or "")) if x)
    return [x.strip() for x in raw.split(",") if x.strip()]


def is_ignored(name, prefixes) -> bool:
    u = (name or "").strip().upper()
    return any(u.startswith(p.upper()) for p in (prefixes or []))


def purge_ignored(cur, domain, prefixes) -> int:
    """把忽略名单命中、且不是网页手工维护的设备从台账彻底清掉（含附属数据）。"""
    prefixes = [x for x in (prefixes or []) if x]
    if not prefixes:
        return 0
    cond = " OR ".join(["name LIKE %s"] * len(prefixes))
    cur.execute("""SELECT id, name FROM device
                   WHERE domain=%s AND source <> 'manual' AND name_locked=0
                     AND (""" + cond + ")",
                [domain] + [x + "%" for x in prefixes])
    rows = cur.fetchall()
    for r in rows:
        did = r["id"]
        for sql in ("DELETE FROM screenshot WHERE device_id=%s",
                    "DELETE FROM device_ack WHERE device_id=%s",
                    "DELETE FROM device_status WHERE device_id=%s",
                    "DELETE FROM metric_history WHERE device_id=%s",
                    "DELETE FROM alert_event WHERE device_id=%s"):
            cur.execute(sql, (did,))
        cur.execute("DELETE FROM device WHERE id=%s", (did,))
        print("[ignore] 已移除忽略设备：%s（id=%s，domain=%s）" % (r["name"], did, domain))
    return len(rows)


def _alert(cur, did, domain, level, kind, title, detail):
    cur.execute("""SELECT id FROM alert_event WHERE device_id=%s AND kind=%s AND status='firing'
                   ORDER BY id DESC LIMIT 1""", (did, kind))
    if cur.fetchone():
        return
    cur.execute("""INSERT INTO alert_event (device_id,domain,level,kind,title,detail,status,started_at)
                   VALUES (%s,%s,%s,%s,%s,%s,'firing',NOW())""",
                (did, domain, level, kind, title, detail or ""))


def _resolve(cur, did):
    cur.execute("""UPDATE alert_event SET status='resolved', resolved_at=NOW()
                   WHERE device_id=%s AND status='firing'""", (did,))


def ensure_offline_streak(cur):
    """离线连续计数表 + 默认阈值写进 app_config（便于网页/配置页调整）。"""
    cur.execute(OFFLINE_STREAK_DDL)
    for dom, n in sorted(DEFAULT_OFFLINE_CYCLES.items()):
        cur.execute("INSERT IGNORE INTO app_config (k, v) VALUES (%s, %s)",
                    (dom + "_offline_cycles", str(n)))


def offline_cycles(cf, domain) -> int:
    """该域「连续多少个周期不在线才发告警」（默认：交换机/服务器 2，空调 3）。"""
    return max(1, int(fnum(cf, "%s_offline_cycles" % domain,
                           DEFAULT_OFFLINE_CYCLES.get(domain, 2))))


def _streak_bump(cur, did) -> int:
    """本轮又不在线 → 连续计数 +1，返回当前计数。"""
    cur.execute("""INSERT INTO device_offline_streak
                   (device_id, streak, first_offline_at, last_offline_at)
                   VALUES (%s, 1, NOW(), NOW())
                   ON DUPLICATE KEY UPDATE streak=streak+1, last_offline_at=NOW()""", (did,))
    cur.execute("SELECT streak FROM device_offline_streak WHERE device_id=%s", (did,))
    r = cur.fetchone()
    return int(r["streak"] if r and r.get("streak") is not None else 1)


def _streak_reset(cur, did):
    """本轮在线 → 清零连续计数（下次再掉线要重新累积）。"""
    cur.execute("DELETE FROM device_offline_streak WHERE device_id=%s", (did,))


def _resolve_kind(cur, did, kind):
    """只解除某一类告警（用于「离线类」），避免把硬件/阈值告警一起关掉。"""
    cur.execute("""UPDATE alert_event SET status='resolved', resolved_at=NOW()
                   WHERE device_id=%s AND kind=%s AND status='firing'""", (did, kind))


def _offline(cur, cf, did, domain, kind, title, detail, text="", level="critical",
             metrics=None):
    """设备本轮不在线：连续 N 个周期才发告警，未到阈值只更新状态文本（观察中）。"""
    n = offline_cycles(cf, domain)
    s_ = _streak_bump(cur, did)
    txt = "%s（连续 %d/%d 个周期不在线%s）" % (
        text, s_, n, "" if s_ >= n else "，观察中暂不告警")
    set_status(cur, did, "offline", txt, metrics or {})
    if s_ >= n:
        _alert(cur, did, domain, level, kind, title, detail)
    return s_, n


# --------------------------------------------------------------------------
# 空调快照看门狗（2026-09-24）
# --------------------------------------------------------------------------
def _systemctl_restart_ac() -> bool:
    try:
        p = subprocess.run(["systemctl", "restart", "ac-monitor"],
                           capture_output=True, timeout=60)
        return p.returncode == 0
    except Exception as e:
        print("[ac-watchdog] 重启 ac-monitor 失败：", e)
        return False


def ac_snapshot_watchdog(cur, cf, restart_fn=None, mtime_fn=None):
    """快照停更看门狗：超过阈值没更新 → 自动重启 ac-monitor（带冷却，防重启风暴）。

    2026-09-24 实测：Playwright 卡在「切换租户」一步 1 小时 44 分没有下文，
    快照停更 113 分钟 → 平台全部空调「上报超时」。systemd 的 Restart= 只能拉起
    「崩溃退出」的进程，拉不起「活着但卡死」的 —— 采集器每分钟都跑，顺手当看门狗。
    阈值/冷却可配：ac_snapshot_stale_restart_minutes(20) / ac_restart_cooldown_minutes(30)。
    """
    need = max(5.0, fnum(cf, "ac_snapshot_stale_restart_minutes", 20))
    cooldown = max(5.0, fnum(cf, "ac_restart_cooldown_minutes", 30)) * 60.0
    try:
        mtime = (mtime_fn or os.path.getmtime)(AC_SNAPSHOT)
    except OSError:
        return None                       # 快照还不存在，交给「未找到快照」的既有逻辑
    age = (time.time() - mtime) / 60.0
    if age < need:
        return None
    last = fnum(cf, "ac_watchdog_last_restart", 0)
    if time.time() - last < cooldown:
        print("[ac-watchdog] 快照已停更 %.0f 分钟，但 %.0f 分钟内刚重启过，本轮跳过"
              % (age, (time.time() - last) / 60.0))
        return None
    ok = (restart_fn or _systemctl_restart_ac)()
    cur.execute("INSERT IGNORE INTO app_config (k, v) VALUES ('ac_watchdog_last_restart', '0')")
    cur.execute("UPDATE app_config SET v=%s WHERE k='ac_watchdog_last_restart'",
                (str(time.time()),))
    print("[ac-watchdog] 快照停更 %.0f 分钟（阈值 %.0f）→ 重启 ac-monitor：%s"
          % (age, need, "已执行" if ok else "失败"))
    return age


# --------------------------------------------------------------------------
# 空调（ac-monitor 全量快照 → MySQL）
# --------------------------------------------------------------------------
def collect_ac():
    return  # 空调监控已下线（2026-09-28）
    return  # 空调监控已下线（2026-09-28）
    with conn() as c, c.cursor() as cur:
        cf = confmap(cur)
        ensure_offline_streak(cur)
        ac_snapshot_watchdog(cur, cf)
        if cf.get("ac_enabled", "1") != "1":
            print("[ac] 已停用，跳过")
            return
        tout = fnum(cf, "ac_report_timeout_minutes", 10)
        if not os.path.exists(AC_SNAPSHOT):
            # 兜底：老版本 ac-monitor 只有告警状态文件
            if not os.path.exists(AC_STATE):
                print(f"[ac] 未找到快照 {AC_SNAPSHOT}（也未找到 {AC_STATE}），跳过")
                return
            with open(AC_STATE, encoding="utf-8") as fh:
                st = json.load(fh)
            prods = {"(告警状态)": [{"code": k, "name": v.get("name", k),
                                     "online": 1 if not v.get("active") else 0,
                                     "report_time": "", "product": v.get("product", "")}
                                    for k, v in (st.get("devices") or {}).items()]}
            snap_time = st.get("updated", "")
        else:
            with open(AC_SNAPSHOT, encoding="utf-8") as fh:
                snap = json.load(fh)
            prods = snap.get("products") or {}
            snap_time = snap.get("updated", "")

        igp = ignore_prefixes(cf, "ac")
        npurged = purge_ignored(cur, "ac", igp)
        n = nb = nskip = 0
        now = datetime.now()

        def load_snapshot():
            """重读 ac-monitor 快照 -> (prods, updated)；失败返回 (None, "")。"""
            try:
                with open(AC_SNAPSHOT, encoding="utf-8") as fh:
                    snap = json.load(fh)
                return snap.get("products") or {}, snap.get("updated", "")
            except Exception:
                return None, ""

        retry_wait = int(fnum(cf, "ac_retry_wait_seconds", 120))   # 取不到时隔多久再取
        stale_need = int(fnum(cf, "ac_stale_hits", 3))             # 连续几次取不到才告警

        def eval_item(did, name, pname, it, now, hits):
            """评估单台设备并落库状态/告警。返回 True=本轮上报超时（取不到新数据）。"""
            nonlocal nb
            online = int(it.get("online") or 0)
            rt = (it.get("report_time") or "").strip()
            age_min = None
            if rt:
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
                    try:
                        age_min = (now - datetime.strptime(rt, fmt)).total_seconds() / 60.0
                        break
                    except Exception:
                        continue
            mets = {"产品": pname}
            if rt:
                mets["上报时间"] = rt[-8:]
            # 快照 props（示例云 propertyMap 的 label->value：室内温度/设定温度/滤网拉堵比…）
            props = it.get("props") or {}
            for plabel, pval in list(props.items())[:8]:
                if str(pval).strip():
                    mets[plabel] = pval
            for plabel, pval in props.items():
                if any(kw in plabel for kw in ("温度", "滤网", "风量", "动压")):
                    try:
                        add_hist(cur, did, plabel,
                                 float(str(pval).replace("%", "").strip()))
                    except Exception:
                        pass
            if age_min is not None:
                mets["上报间隔min"] = round(age_min, 1)
                add_hist(cur, did, "report_age_min", age_min)
            state_txt = (it.get("state") or "").strip()
            if not online:
                _offline(cur, cf, did, "ac", "ac_offline", f"空调设备离线：{name}",
                         pname, text="设备离线", metrics=mets)
                nb += 1
                return False
            # 本轮在线 → 清零连续计数，并解掉可能挂着的离线告警
            _streak_reset(cur, did)
            _resolve_kind(cur, did, "ac_offline")
            if "故障" in state_txt:
                set_status(cur, did, "bad", f"设备状态：{state_txt}", mets)
                _alert(cur, did, "ac", "critical", "ac_state",
                       f"设备状态故障：{name}（{state_txt}）", pname)
                nb += 1
                return False
            if "预警" in state_txt:
                set_status(cur, did, "warn", f"设备状态：{state_txt}", mets)
                _alert(cur, did, "ac", "warning", "ac_state",
                       f"设备状态预警：{name}（{state_txt}）", pname)
                nb += 1
                return False
            if age_min is not None and age_min > tout:
                nb += 1
                if hits >= stale_need:
                    # 连续 stale_need 次取不到（每次间隔 retry_wait 秒）才真正告警
                    set_status(cur, did, "warn",
                               f"上报超时 {age_min:.0f} 分钟（连续 {hits} 次未取到数据）", mets)
                    _alert(cur, did, "ac", "warning", "ac_timeout",
                           f"上报超时：{name}（{age_min:.0f} 分钟，连续 {hits} 次未取到数据）", pname)
                    return True
                set_status(cur, did, "warn",
                           f"上报超时 {age_min:.0f} 分钟（连续 {hits}/{stale_need} 次，观察中，未告警）",
                           mets)
                return True
            set_status(cur, did, "ok", "在线且上报正常", mets)
            _resolve(cur, did)
            return False

        deferred = []      # 上报超时观察名单 [(did, name, pname, code)]
        for pname, items in prods.items():
            for it in items:
                code = it.get("code") or ""
                if not code:
                    continue
                name = it.get("name") or code
                if is_ignored(name, igp):
                    nskip += 1                 # 测试设备：不纳管
                    continue
                did = upsert_device(cur, "ac", code, name, "", pname, "", "",
                                    {"product": pname}, sort=400)
                n += 1
                if eval_item(did, name, pname, it, now, hits=1):
                    deferred.append((did, name, pname, code))

        # 取不到数据 → 等 retry_wait 秒再重取快照，连续 stale_need 次都取不到才告警
        attempt = 1
        while deferred and attempt < stale_need:
            attempt += 1
            print("[ac] %d 台上报超时，%d 秒后做第 %d/%d 次重取..."
                  % (len(deferred), retry_wait, attempt, stale_need))
            time.sleep(retry_wait)
            now = datetime.now()
            prods2, _snap2 = load_snapshot()
            lookup = {}
            if prods2:
                for _pn, items2 in prods2.items():
                    for it2 in items2:
                        if it2.get("code"):
                            lookup[it2["code"]] = (_pn, it2)
            still = []
            for did, name, pname, code in deferred:
                found = lookup.get(code)
                if found:
                    pname2, it2 = found
                    if eval_item(did, name, pname2, it2, now, hits=attempt):
                        still.append((did, name, pname, code))
                else:
                    still.append((did, name, pname, code))   # 快照里没了：继续观察
            deferred = still
        note = f"快照时间 {snap_time}"
        if nskip or npurged:
            note += f"；忽略 {nskip} 个" + (f"，清理 {npurged} 个" if npurged else "")
        cur.execute("""INSERT INTO collect_run (source,started_at,finished_at,ok,devices,errors,note)
                       VALUES ('ac',%s,NOW(),1,%s,%s,%s)""",
                    (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), n, nb, note))
    print(f"[ac] 同步 {n} 个空调设备（异常 {nb}）"
          + (f"；忽略名单跳过 {nskip} 个" if nskip else "")
          + (f"，清理历史残留 {npurged} 个" if npurged else ""))


# --------------------------------------------------------------------------
# Nginx：每 6 小时把远端配置清单/内容增量同步进本机 FTS5 索引
# --------------------------------------------------------------------------
def collect_nginx():
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import mon_nginx
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 后台调度已由 due(interval_nginx) 节流，这里 ttl=0 跳过页面级 30s 判断，
    # 保证到点一定真正检查远端清单（只拉 size/mtime 变化的文件内容）。
    st = mon_nginx.sync_index(ttl=0)
    print("[nginx] 索引 %s 个文件 / %s 行，本次变更 %s 个（%s ms）"
          % (st.get("files"), st.get("indexed_lines"), st.get("changed"), st.get("ms")))
    _record_run("nginx", started, st.get("files", 0), 0,
                "行 %s / 变更 %s" % (st.get("indexed_lines", 0), st.get("changed", 0)))


# --------------------------------------------------------------------------
# DNS(BIND)：每 6 小时把服务器 zone 记录同步到平台快照，外部变更记审计
# --------------------------------------------------------------------------
def collect_vpn():
    """VPN（防火墙 SSL VPN 用户）快照同步。"""
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import app as _app
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ok, det = _app.vpn_sync(force=True)
    print("[vpn] %s" % det)
    _record_run("vpn", started, 0, 0, det)


def collect_dns():
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import mon_dns
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    r = mon_dns.sync_snapshot()
    print("[dns] 同步 %s 个 zone / %s 条记录，外部变更 %s 处"
          % (r.get("zones"), r.get("records"), r.get("changes")))
    _record_run("dns", started, r.get("zones", 0), 0,
                "记录 %s 条 / 外部变更 %s 处" % (r.get("records", 0), r.get("changes", 0)))


# --------------------------------------------------------------------------
# 展厅大屏：超过设定时长没收到上报 → 判离线
# （阈值 exhibition_stale_minutes 按「展厅」类型配置；0 = 不检查）
# --------------------------------------------------------------------------
def collect_exhibition():
    with conn() as c, c.cursor() as cur:
        cf = confmap(cur)
        if cf.get("exhibition_enabled", "1") != "1":
            print("[exhibition] 已停用，跳过")
            return
        stale_min = fnum_any(cf, ("exhibition_stale_minutes",), 0)
        if stale_min <= 0:
            cur.execute("""INSERT INTO collect_run (source,started_at,finished_at,ok,devices,errors,note)
                           VALUES ('exhibition',%s,NOW(),1,0,0,%s)""",
                        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "已检查（未启用离线判定）"))
            print("[exhibition] 未开启「长时间未上报」判定（exhibition_stale_minutes=0），跳过")
            return
        cur.execute("""SELECT d.id, d.name, s.last_seen, s.status
                       FROM device d LEFT JOIN device_status s ON s.device_id=d.id
                       WHERE d.domain='exhibition' AND d.enabled=1""")
        rows = cur.fetchall()
        n_stale = 0
        for r in rows:
            ls = r["last_seen"]
            if ls is None:
                continue
            age = (datetime.now() - ls).total_seconds() / 60.0
            if age > stale_min:
                n_stale += 1
                set_status(cur, r["id"], "offline",
                           "超过 %.0f 分钟未收到上报（最近 %s）"
                           % (stale_min, ls.strftime("%m-%d %H:%M")), {})
                _alert(cur, r["id"], "exhibition", "critical", "report_stale",
                       "展厅屏长时间未上报：%s" % r["name"], "%.0f 分钟未收到上报" % age)
            elif (r["status"] or "") == "offline":
                _resolve(cur, r["id"])
        cur.execute("""INSERT INTO collect_run (source,started_at,finished_at,ok,devices,errors,note)
                       VALUES ('exhibition',%s,NOW(),1,%s,%s,%s)""",
                    (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), len(rows), n_stale,
                     "离线判定阈值 %.0f 分钟" % stale_min))
    print("[exhibition] 检查 %d 块屏，判定离线 %d 块" % (len(rows), n_stale))


# --------------------------------------------------------------------------
# 7 天保留
# --------------------------------------------------------------------------
def retain():
    with conn() as c, c.cursor() as cur:
        cf = confmap(cur)
        days = max(1, int(fnum(cf, "retention_days", 7)))
        cut = datetime.now() - timedelta(days=days)
        cur.execute("DELETE FROM metric_history WHERE ts < %s", (cut,))
        n1 = cur.rowcount
        cur.execute("DELETE FROM collect_run WHERE started_at < %s", (cut,))
        n2 = cur.rowcount
        cur.execute("DELETE FROM alert_event WHERE status<>'firing' AND started_at < %s", (cut,))
        n3 = cur.rowcount
        cur.execute("SELECT id, rel_path FROM screenshot WHERE captured_at < %s", (cut,))
        old = cur.fetchall()
        nfile = 0
        for r in old:
            p = os.path.join(SHOTS_ROOT, r["rel_path"])
            try:
                if os.path.exists(p):
                    os.remove(p)
                    nfile += 1
            except Exception as e:
                print("删除截图失败", p, e)
        if old:
            cur.execute("DELETE FROM screenshot WHERE captured_at < %s", (cut,))
        # 清理空目录
        try:
            for d in os.listdir(SHOTS_ROOT):
                dp = os.path.join(SHOTS_ROOT, d)
                if os.path.isdir(dp) and not os.listdir(dp):
                    os.rmdir(dp)
        except Exception:
            pass
        # 空调监控自身截图目录
        ac_shots = "/opt/ac-monitor/shots"
        if os.path.isdir(ac_shots):
            for f in os.listdir(ac_shots):
                p = os.path.join(ac_shots, f)
                try:
                    if os.path.isfile(p) and datetime.fromtimestamp(os.path.getmtime(p)) < cut:
                        os.remove(p)
                except Exception:
                    pass
        # 用户操作日志：保留 6 个月（独立周期，比指标/截图长得多）
        try:
            ulog_cut = datetime.now() - timedelta(days=180)
            cur.execute("DELETE FROM user_op_log WHERE ts < %s", (ulog_cut,))
            n4 = cur.rowcount
        except Exception as e:
            print("[retain] 清理用户操作日志失败:", e)
            n4 = 0
    print(f"[retain] 保留 {days} 天：指标 -{n1}，采集记录 -{n2}，告警 -{n3}，截图记录 -{len(old)}（文件 -{nfile}）")
    print(f"[retain] 用户操作日志保留 180 天：清理 {n4} 条")


def _mac_ding_signed(webhook, secret, title, md):
    """MAC 登记机器人推送（webhook + 加签）。返回 (ok, err)。"""
    try:
        url = (webhook or "").strip()
        if not url:
            return False, "未配置 mac_ding_webhook"
        secret = (secret or "").strip()
        if secret:
            ts = str(round(time.time() * 1000))
            sign = base64.b64encode(hmac.new(
                secret.encode(), ("%s\n%s" % (ts, secret)).encode(),
                hashlib.sha256).digest()).decode()
            url += "&timestamp=%s&sign=%s" % (ts, urllib.parse.quote_plus(sign))
        req = urllib.request.Request(
            url, data=json.dumps({"msgtype": "markdown",
                                  "markdown": {"title": title, "text": md}}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            out = json.loads(resp.read().decode("utf-8", "replace"))
        if out.get("errcode") != 0:
            return False, "errcode=%s %s" % (out.get("errcode"), out.get("errmsg"))
        return True, ""
    except Exception as e:
        return False, str(e)[:200]


def mac_daily_report():
    """MAC 登记日报：每天 09:00 后第一轮采集发一次（幂等：成功才记当天标记）。

    内容：登记统计 + 当天全部 新增/修改/删除 明细（来自 mac_op_log，
    是否实时推送过也会标注）。无操作也发（纯统计）。
    """
    now = datetime.now()
    if now.hour < 9:
        return
    today = now.strftime("%Y-%m-%d")
    webhook = secret = ""
    ops, regions = [], []
    total = cf_n = 0
    with conn() as c, c.cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS mac_op_log (
                         id BIGINT AUTO_INCREMENT PRIMARY KEY,
                         op VARCHAR(10) NOT NULL,
                         mac CHAR(12) NOT NULL,
                         mac_fmt VARCHAR(20) NOT NULL DEFAULT '',
                         name VARCHAR(60) NOT NULL DEFAULT '',
                         summary VARCHAR(500) NOT NULL DEFAULT '',
                         pushed TINYINT(1) NOT NULL DEFAULT 0,
                         by_user VARCHAR(60) NOT NULL DEFAULT '',
                         created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                         KEY idx_day (created_at)
                       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        cur.execute("SELECT v FROM app_config WHERE k='mac_daily_last'")
        row = cur.fetchone()
        if row and str(row.get("v") or "") >= today:
            return
        cur.execute("SELECT v FROM app_config WHERE k='mac_daily_last_ts'")
        _rts = cur.fetchone()
        last_ts = str(_rts.get("v") or "") if _rts else ""
        cutoff = last_ts or (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("SELECT v FROM app_config WHERE k='mac_ding_webhook'")
        w = cur.fetchone()
        webhook = (w.get("v") if w else "") or ""
        cur.execute("SELECT v FROM app_config WHERE k='mac_ding_secret'")
        sc = cur.fetchone()
        secret = (sc.get("v") if sc else "") or ""
        cur.execute("SELECT op, mac_fmt, name, summary, pushed, by_user, "
                    "DATE_FORMAT(created_at, '%%m-%%d %%H:%%i') AS tm FROM mac_op_log "
                    "WHERE created_at >= %s ORDER BY id", (cutoff,))
        ops = cur.fetchall()
        cur.execute("SELECT COUNT(*) AS c FROM mac_registry")
        total = cur.fetchone()["c"]
        cur.execute("SELECT region, COUNT(*) AS c FROM mac_registry GROUP BY region ORDER BY c DESC")
        regions = cur.fetchall()
        cur.execute("SELECT COUNT(*) AS c FROM mac_registry WHERE conflict=1")
        cf_n = cur.fetchone()["c"]
    n_add = sum(1 for o in ops if o["op"] == "add")
    n_edit = sum(1 for o in ops if o["op"] == "edit")
    n_del = sum(1 for o in ops if o["op"] == "del")
    cn = {"add": "新增", "edit": "修改", "del": "删除"}
    md = ["### 📒 MAC 地址登记日报（%s）" % today, ""]
    md.append("**统计**：登记共 **%s** 条 ｜ 自昨日日报以来 新增 %s · 修改 %s · 删除 %s ｜ 转手冲突 %s"
              % (total, n_add, n_edit, n_del, cf_n))
    if regions:
        md.append("")
        md.append("区域分布：" + " ｜ ".join("%s **%s**" % (r.get("region") or "未分区", r.get("c"))
                                       for r in regions))
    md.append("")
    if ops:
        md.append("**操作明细**（自昨日日报以来，%d 条）：" % len(ops))
        for o in ops[:50]:
            line = "- %s **[%s]** %s（%s）by %s" % (
                o["tm"], cn.get(o["op"], o["op"]), o["mac_fmt"],
                o["name"] or "-", o["by_user"] or "-")
            if o["summary"]:
                line += "：" + o["summary"]
            if o["pushed"]:
                line += " ✅已实时推送"
            md.append(line)
        if len(ops) > 50:
            md.append("…等共 %d 条" % len(ops))
    else:
        md.append("自昨日日报以来暂无登记操作。")
    okk, err = _mac_ding_signed(webhook, secret, "MAC 登记日报", "\n".join(md))
    if okk:
        with conn() as c, c.cursor() as cur:
            cur.execute("INSERT INTO app_config (k, v, grp, label) VALUES "
                        "('mac_daily_last', %s, 'legacy', 'MAC 日报上次发送日') "
                        "ON DUPLICATE KEY UPDATE v=VALUES(v)", (today,))
            cur.execute("INSERT INTO app_config (k, v, grp, label) VALUES "
                        "('mac_daily_last_ts', %s, 'legacy', 'MAC 日报上次发送时间') "
                        "ON DUPLICATE KEY UPDATE v=VALUES(v)",
                        (now.strftime("%Y-%m-%d %H:%M:%S"),))
        print("[mac-daily] 日报已发送（今日操作 %d 条：新增 %d / 修改 %d / 删除 %d）"
              % (len(ops), n_add, n_edit, n_del))
    else:
        print("[mac-daily] 发送失败，下一轮重试:", err)


def _record_run(source, started, devices=0, errors=0, note=""):
    """把本轮采集写进 collect_run —— due() 的间隔节流就是靠它算「距上次成功采集多久」。"""
    try:
        with conn() as c, c.cursor() as cur:
            cur.execute("""INSERT INTO collect_run
                             (source,started_at,finished_at,ok,devices,errors,note)
                           VALUES (%s,%s,NOW(),1,%s,%s,%s)""",
                        (source, started, devices, errors, note[:200]))
    except Exception as e:                                    # noqa: BLE001
        print("[%s] 写 collect_run 失败（不影响数据）：%s" % (source, e))


def _load_sibling(name):
    """按本地/服务器两种目录结构导入同目录模块。"""
    import os as _os
    import sys as _sys
    here = _os.path.dirname(_os.path.abspath(__file__))
    for cand in (_os.path.dirname(here), here):
        if _os.path.exists(_os.path.join(cand, name + ".py")):
            if cand not in _sys.path:
                _sys.path.insert(0, cand)
            break
    return __import__(name)


def collect_access():
    """只做「终端接入定位」：ARP 表（SNMP）+ 各交换机 MAC 表（FDB）→ endpoint_access。

    完整流量采集里最贵的是防火墙 3 万条会话明细（20~60s）与交换机 FDB（约 40s）；
    这里只要后者的定位结果，所以**不读会话明细**，实测约 45~60 秒。
    """
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    t0 = time.time()
    mon_traffic = _load_sibling("mon_traffic")
    errs = []
    arp, _ifn, e1 = mon_traffic.arp_table()
    errs += (e1 or [])
    loc = mon_traffic.locate_access(errs)
    rows = []
    for a in arp:
        hit = loc["by_mac"].get(mon_traffic.mac_hex(a.get("mac")))
        if not hit or hit.get("uplink"):
            continue
        sw = hit.get("sw") or {}
        rows.append((a.get("ip") or "", a.get("mac") or "", sw.get("code") or "",
                     sw.get("name") or "", sw.get("ip") or "",
                     mon_traffic.short_port(hit.get("port")), int(hit.get("vlan") or 0)))
    saved = mon_traffic.save_endpoint_access(rows)
    print("[access] ARP %s 条 → 定位到 %s 个终端 → 落库 %s 行（%.0fs）%s"
          % (len(arp), len(rows), saved, time.time() - t0,
             ("；异常：" + "; ".join(errs[:2])) if errs else ""))
    _record_run("access", started, len(rows), len(errs), "%.1fs" % (time.time() - t0))
    return {"arp": len(arp), "located": len(rows), "saved": saved,
            "seconds": round(time.time() - t0, 1)}


def collect_linkcheck():
    """交换机之间链路互测 + 设备可达性（写 topo_link / topo_node）。"""
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    t0 = time.time()
    mon_linkcheck = _load_sibling("mon_linkcheck")
    st = mon_linkcheck.run(with_links=True)
    r, l = st.get("reach") or {}, st.get("links") or {}
    n_dev = int(r.get("devices") or 0)
    print("[linkcheck] 可达 %s/%s（不可达 %s）；链路互测 %s 条：通 %s / 不通 %s / 未知 %s（%.0fs）"
          % (r.get("reachable"), r.get("devices"), r.get("unreachable"),
             l.get("links"), l.get("up"), l.get("down"), l.get("unknown"), st.get("seconds") or 0))
    _record_run("linkcheck", started, n_dev, int(r.get("unreachable") or 0),
                "%.1fs" % (time.time() - t0))
    return st


def collect_reach():
    """只做平台侧可达性探测（比链路互测轻，可更频繁）。"""
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    t0 = time.time()
    mon_linkcheck = _load_sibling("mon_linkcheck")
    st = mon_linkcheck.scan_reachability()
    print("[reach] 可达 %s/%s（不可达：%s）"
          % (st.get("reachable"), st.get("devices"),
             ", ".join(st.get("unreachable_ips") or []) or "无"))
    _record_run("reach", started, int(st.get("devices") or 0),
                int(st.get("unreachable") or 0), "%.1fs" % (time.time() - t0))
    return st


def collect_vlan():
    """采交换机 VLAN 台账（display vlan brief / vlan all + ip interface brief）。"""
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    t0 = time.time()
    mon_vlan = _load_sibling("mon_vlan")
    st = mon_vlan.collect()
    print("[vlan] 采到 %s 台 / %s 行（%.0fs）%s"
          % (st.get("switches"), st.get("rows"), st.get("seconds") or 0,
             ("；异常：" + "; ".join(st.get("errors") or [])) if st.get("errors") else ""))
    _record_run("vlan", started, int(st.get("switches") or 0),
                len(st.get("errors") or []), "%.1fs" % (time.time() - t0))
    return st


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "all"
    force = "--force" in sys.argv
    # 明确指定单个来源（如 `collect.py switch`）时不受间隔节流，便于手动排查
    explicit = mode != "all"

    def run(label, fn, src):
        if explicit or force:
            fn()
            return
        ok, every, el = due(src)
        if ok:
            fn()
        else:
            print("[%s] 未到采集间隔（%d 分钟，已过 %.1f 分钟），跳过"
                  % (label, every, el if el is not None else 0))

    if mode in ("all", "prom", "switch"):
        try:
            run("switch", collect_switch, "switch")
        except Exception as e:
            print("[switch] 失败:", e)
    if mode in ("all", "prom", "server"):
        try:
            run("server", collect_server, "server")
        except Exception as e:
            print("[server] 失败:", e)
    if mode in ("all", "ac"):
        try:
            pass  # 空调监控已下线（2026-09-28）
        except Exception as e:
            print("[ac] 失败:", e)
    if mode in ("all", "exhibition"):
        try:
            run("exhibition", collect_exhibition, "exhibition")
        except Exception as e:
            print("[exhibition] 失败:", e)
    if mode in ("all", "vpn"):
        try:
            run("vpn", collect_vpn, "vpn")
        except Exception as e:
            print("[vpn] 失败:", e)
    if mode in ("all", "dns"):
        try:
            run("dns", collect_dns, "dns")
        except Exception as e:
            print("[dns] 失败:", e)
    if mode in ("all", "nginx"):
        try:
            run("nginx", collect_nginx, "nginx")
        except Exception as e:
            print("[nginx] 失败:", e)
    # 孤儿告警清理（设备删了但告警还挂着 → 永远无法恢复）
    try:
        with conn() as c, c.cursor() as cur:
            n_orphan = cleanup_orphan_alerts(cur)
        if n_orphan:
            print("[alert] 本次清理孤儿告警 %d 条" % n_orphan)
    except Exception as e:
        print("[alert] 孤儿告警清理失败:", e)
    if mode in ("all", "retain"):
        try:
            retain()
        except Exception as e:
            print("[retain] 失败:", e)
    if mode in ("all", "alerts"):
        # 告警推送：把未推送的告警 / 恢复通知发到钉钉机器人（网页告警中心同步显示状态）
        try:
            import os as _os
            import sys as _sys
            _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
            import mon_alert
            st = mon_alert.push_pending()
            if st.get("firing") or st.get("resolved") or st.get("failed"):
                print("[alerts] 推送告警 %s 条（带确认按钮 %s / 纯文本 %s）"
                      " / 恢复通知 %s 条 / 失败 %s 条"
                      % (st.get("firing"), st.get("with_btn"), st.get("no_btn"),
                         st.get("resolved"), st.get("failed")))
        except Exception as e:
            print("[alerts] 失败:", e)
    if mode in ("all", "access"):
        # 终端接入定位（ARP 表 + 各交换机 MAC 表）→ endpoint_access：
        # 整网 3D 架构图的「终端挂在哪台交换机哪个口」就是它，比完整流量采集轻得多
        try:
            run("access", collect_access, "access")
        except Exception as e:
            print("[access] 失败:", e)
    if mode in ("all", "linkcheck"):
        # 链路互测（交换机之间互相 ping 验证链路）+ 设备可达性（平台侧 ping）
        # 结果写 topo_link / topo_node：3D 拓扑上节点绿/红、链路蓝/红
        try:
            run("linkcheck", collect_linkcheck, "linkcheck")
        except Exception as e:
            print("[linkcheck] 失败:", e)
    if mode in ("all", "reach"):
        # 只做可达性（轻量，间隔更短）：单独跑时不受 linkcheck 的长间隔节流
        try:
            run("reach", collect_reach, "reach")
        except Exception as e:
            print("[reach] 失败:", e)
    if mode in ("all", "vlan"):
        # VLAN 台账（3D VLAN 关系图数据源；VLAN 配置很少变，间隔较长）
        try:
            run("vlan", collect_vlan, "vlan")
        except Exception as e:
            print("[vlan] 失败:", e)
    if mode in ("all", "mac"):
        # MAC 登记日报：每天 09:00 后第一轮采集触发一次（内部幂等）
        try:
            mac_daily_report()
        except Exception as e:
            print("[mac-daily] 失败:", e)
