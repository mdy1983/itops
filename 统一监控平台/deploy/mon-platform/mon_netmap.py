# -*- coding: utf-8 -*-
"""整网 3D 架构数据：☁ 云/互联网 → 🛡 出口安全 → 🧠 核心 → 🔀 汇聚/控制 → 🔌 接入 → 🖥 终端/业务。

设计原则（与 /topo、/vlan 一致）：
  · **不新采设备**：全部读平台已有的库与缓存 → 页面秒开（毫秒级），零设备负载
  · **分层按真实角色**：核心/汇聚/接入由交换机角色判定（先「汇聚」后「接入」，
    否则「接入交换机(汇聚)」会落错层）
  · **接入关系用实测**：终端挂在哪台交换机的哪个口，来自 15 分钟一轮流量采集
    顺带落库的 endpoint_access（交换机 MAC 表实测）；没有则按域推断并标「推断」
  · **状态用实测**：交换机=平台 ping 可达性；终端=device_status；云=纳管通道最近运行

数据来源：
  topo_node / topo_link      交换机角色/位置/可达性 + 互连（端口 + 双向互测 + 时延）
  endpoint_access            终端接入定位（IP → 交换机 / 端口 / VLAN）
  device / device_status     四域台账与状态（交换机、展厅大屏、服务器）
  collect_run                纳管通道最近一次运行（switch/server/exhibition/ac/reach/linkcheck）
  mon_traffic.read_cache()   出口 WAN 利用率、无线客户端数
"""
from __future__ import annotations

import json
import os
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
try:
    with open(os.path.join(_HERE, "conf", "config.json"), encoding="utf-8") as _f:
        _CONF = json.load(_f)
except Exception:                                            # pragma: no cover
    _CONF = {}

# --------------------------------------------------------------------------
# 六层定义（从上到下，JS 按这个顺序排 y）
# --------------------------------------------------------------------------
LAYERS = (
    ("cloud", "云 / 互联网", "☁", "阿里/腾讯云、示例云、钉钉"),
    ("edge", "出口安全", "🛡", "防火墙与出口链路"),
    ("core", "核心", "🧠", "核心交换"),
    ("dist", "汇聚 / 控制", "🔀", "汇聚、AC、服务器/代码交换机"),
    ("access", "接入", "🔌", "接入 / POE / 办公"),
    ("end", "终端 / 业务", "🖥", "服务器、展厅大屏、无线、管理主机"),
)
LAYER_IDS = [x[0] for x in LAYERS]
LAYER_CN = {x[0]: x[1] for x in LAYERS}
LAYER_ICON = {x[0]: x[2] for x in LAYERS}
LAYER_DESC = {x[0]: x[3] for x in LAYERS}

# 通道 → 界面上怎么说（纳管通道健康度来自 collect_run）
CHANNELS = (
    ("switch", "交换机采集", "SSH/SNMP"),
    ("server", "服务器采集", "SSH"),
    ("exhibition", "展厅大屏巡检", "站内 API"),
    ("reach", "设备可达性", "ICMP"),
    ("linkcheck", "链路互测", "交换机互 ping"),
)

# 域 → 展示
DOMAIN_CN = {"switch": "交换机", "exhibition": "展厅大屏", "server": "服务器"}

# 终端层里各域的默认归属交换机（endpoint_access 没定位到时按域推断）
FALLBACK_ROLE = {"exhibition": "展厅", "server": "服务器汇聚", "switch": "核心"}


def conn():
    """只读连接（autocommit，DictCursor）。"""
    db = (_CONF.get("database") or {})
    if not db:
        raise RuntimeError("缺少 database 配置")
    import pymysql
    return pymysql.connect(host=db["host"], user=db["user"], password=db["password"],
                           database=db["database"], charset="utf8mb4", autocommit=True,
                           connect_timeout=5, cursorclass=pymysql.cursors.DictCursor)


def switch_layer(role) -> str:
    """交换机角色 → 层 id。

    顺序有讲究：**先判「汇聚」再判「接入」** —— 否则「接入交换机(汇聚)」会落到接入层。
    """
    r = str(role or "")
    low = r.lower()
    if "防火墙" in r or "firewall" in low or "安全" in r:
        return "edge"
    if "核心" in r:
        return "core"
    if "AC" in r.upper() or "无线" in r or "WLC" in r.upper():
        return "dist"
    if "汇聚" in r:
        return "dist"
    if "服务器管理" in r or "代码服务器" in r:
        return "dist"
    return "access"


def _status_of_switch(reach_ok) -> str:
    if reach_ok == 1:
        return "ok"
    if reach_ok == 0:
        return "bad"
    return "unknown"


def _norm_status(st) -> str:
    """device_status.status → 统一状态（acked 视为正常，与总览口径一致）。"""
    s = str(st or "").lower()
    if s in ("ok", "acked"):
        return "ok"
    if s == "warn":
        return "warn"
    if s in ("bad", "err", "error"):
        return "bad"
    if s == "offline":
        return "offline"
    return "unknown"


# --------------------------------------------------------------------------
# 读数据（每个都是「读不到就空」，任何一块失败都不影响整图）
# --------------------------------------------------------------------------
def _rows(cur, sql, args=None) -> list:
    try:
        cur.execute(sql, args or None)
        return list(cur.fetchall() or [])
    except Exception as e:                                   # noqa: BLE001
        print("[netmap] 查询失败（忽略）：%s | %s" % (e, sql[:70]))
        return []


def _switches(cur) -> list:
    """交换机（含防火墙/AC）行：预存拓扑（含可达性）+ 台账状态。

    ⚠ 两张表**字符集 collation 不一致**（topo_node.ip 是 utf8mb4_unicode_ci，
    device.host 是 utf8mb4_0900_ai_ci），一旦把两张表按 IP 直接关联，
    就会报 "Illegal mix of collations" 并被 _rows 静默吞掉 → 可达性全变成「未探测」。
    所以这里**分两条查询、在 Python 里按 IP 合并**（终端那边也是这么做的）。
    """
    devs = {}
    for r in _rows(cur, """SELECT d.host AS host, d.id AS did, d.name, d.code, d.role,
                                  d.location, d.model_hint, s.status AS dev_status,
                                  s.status_text, s.last_seen
                           FROM device d
                           LEFT JOIN device_status s ON s.device_id = d.id
                           WHERE d.domain='switch' AND d.enabled=1"""):
        devs[str(r.get("host"))] = r
    nodes = _rows(cur, """SELECT ip, device_id, name, code, role, location, model,
                                 ports, enabled, fdb, access,
                                 reach_ok, reach_ms, reach_at
                          FROM topo_node ORDER BY ip""")
    if nodes:
        for n in nodes:
            d = devs.get(str(n.get("ip"))) or {}
            n["device_id"] = n.get("device_id") or d.get("did")
            n["dev_status"] = d.get("dev_status")
            n["status_text"] = d.get("status_text")
            n["last_seen"] = d.get("last_seen")
        return nodes
    # 库里还没有预存拓扑（首次部署）→ 只用设备台账，可达性留空
    return [{"device_id": r.get("did"), "ip": r.get("host"), "name": r.get("name"),
             "code": r.get("code"), "role": r.get("role"), "location": r.get("location"),
             "model": r.get("model_hint"), "reach_ok": None, "reach_ms": None,
             "reach_at": None, "dev_status": r.get("dev_status"),
             "status_text": r.get("status_text"), "last_seen": r.get("last_seen"),
             "fdb": None, "access": None}
            for r in sorted(devs.values(), key=lambda x: str(x.get("host")))]


def _links(cur) -> list:
    return _rows(cur, """SELECT a, b, a_port, b_port, a2b_ok, b2a_ok, a2b_ms, b2a_ms,
                                tested_at, test_detail
                         FROM topo_link ORDER BY a, b""")


def _endpoints(cur, doms) -> list:
    """终端设备（展厅大屏 / 服务器），带状态。"""
    if not doms:
        return []
    ph = ",".join(["%s"] * len(doms))
    return _rows(cur, """SELECT d.id, d.domain, d.code, d.name, d.host, d.location, d.role,
                                s.status, s.status_text, s.last_seen, s.last_seen AS seen
                         FROM device d
                         LEFT JOIN device_status s ON s.device_id = d.id
                         WHERE d.domain IN (%s) AND d.enabled=1
                         ORDER BY d.domain, d.sort_order, d.id""" % ph, tuple(doms))


def _access_map(cur) -> dict:
    """endpoint_access：IP → 接入交换机/端口/VLAN（FDB 实测）。"""
    out = {}
    for r in _rows(cur, """SELECT ip, mac, sw_code, sw_name, sw_ip, port, vlan, seen_at
                           FROM endpoint_access"""):
        out[str(r.get("ip"))] = r
    return out


def _channels(cur) -> dict:
    """纳管通道最近一次运行 + 近 2 天错误数。"""
    out = {}
    for r in _rows(cur, """SELECT source, MAX(started_at) AS last, COUNT(*) AS runs,
                                  SUM(errors) AS errs
                           FROM collect_run
                           WHERE started_at > NOW() - INTERVAL 2 DAY
                           GROUP BY source"""):
        last = r.get("last")
        out[str(r.get("source"))] = {
            "last": last.strftime("%Y-%m-%d %H:%M:%S") if last else "",
            "age_s": int(time.time() - last.timestamp()) if last else None,
            "runs": int(r.get("runs") or 0), "errors": int(r.get("errs") or 0)}
    return out


def _last_alert_push(cur) -> str:
    r = _rows(cur, "SELECT MAX(pushed_at) AS at FROM alert_event WHERE push_ok=1")
    at = (r[0] or {}).get("at") if r else None
    return at.strftime("%Y-%m-%d %H:%M:%S") if at else ""


def _active_alert_counts(cur, doms) -> dict:
    """与告警中心 /alerts 完全同源的「未恢复 / 已确认」台账条数。

    整网架构原来把「黄色节点数」也叫「告警」，而告警中心显示的是
    alert_event 里未恢复的记录数 —— 采集链路滞后等节点健康度会被算进前者，
    两页数字就对不上。这里单独按台账口径取数，供统计条显示。
    """
    out = {"active_alerts": 0, "acked_alerts": 0}
    ds = tuple(d for d in (doms or ()) if d in DOMAIN_CN)
    if not ds:
        return out
    ph = ",".join(["%s"] * len(ds))
    rows = _rows(cur, "SELECT status, COUNT(*) AS c FROM alert_event "
                      "WHERE status IN ('firing','acked') AND domain IN (" + ph + ") "
                      "GROUP BY status", ds)
    for r in rows or []:
        if r.get("status") == "firing":
            out["active_alerts"] = int(r.get("c") or 0)
        elif r.get("status") == "acked":
            out["acked_alerts"] = int(r.get("c") or 0)
    return out


def _cache_bits() -> dict:
    """从流量缓存里取「出口利用率 / 无线客户端数 / ARP 在线」。"""
    out = {"wans": [], "wlan": 0, "arp_count": 0, "ts": "", "age": None}
    try:
        import mon_traffic
        d, age = mon_traffic.read_cache()
        if d:
            out["wans"] = d.get("wans") or []
            out["wlan"] = int((d.get("fdb") or {}).get("wlan") or 0)
            out["arp_count"] = int(d.get("arp_count") or 0)
            out["ts"] = d.get("ts") or ""
            out["age"] = int(age) if age else None
    except Exception as e:                                   # noqa: BLE001
        print("[netmap] 读流量缓存失败（忽略）：%s" % e)
    return out


def _node_alerts(cur, doms) -> dict:
    """按 device_id 聚合「未恢复」告警明细，供 3D 节点详情面板展示。

    只在节点处于 warn / bad / offline 时才有展示意义；这里不判断状态，
    统一取回让前端按需要渲染（也便于「已确认但仍异常」的节点看到台账）。

    注意 `%` 格式化陷阱：SQL 里若带字面 `%` 必须写 `%%`，本查询无字面 `%`，
    但 in 占位符是 `%s`，故用字符串拼接生成 IN 列表、参数化传值。
    """
    out = {}
    ds = tuple(d for d in (doms or ()) if d in DOMAIN_CN)
    if not ds:
        return out
    ph = ",".join(["%s"] * len(ds))
    rows = _rows(cur, """SELECT a.id, a.device_id, a.domain, a.level, a.kind, a.title,
                                a.detail, a.status, a.started_at, a.acked_at, a.acked_by,
                                a.pushed_at, a.push_ok
                         FROM alert_event a
                         WHERE a.status IN ('firing','acked') AND a.domain IN (""" + ph + """)
                         ORDER BY FIELD(a.level,'critical','warn','warning','info'),
                                  a.started_at DESC""", ds)
    for r in rows or []:
        did = r.get("device_id")
        if did is None:
            continue
        out.setdefault(int(did), []).append({
            "id": int(r["id"]),
            "level": str(r.get("level") or "warn"),
            "kind": str(r.get("kind") or ""),
            "title": str(r.get("title") or ""),
            "detail": str(r.get("detail") or ""),
            "status": str(r.get("status") or ""),
            "started_at": r.get("started_at").strftime("%Y-%m-%d %H:%M:%S")
                          if r.get("started_at") else "",
            "acked_at": r.get("acked_at").strftime("%Y-%m-%d %H:%M:%S")
                        if r.get("acked_at") else "",
            "acked_by": str(r.get("acked_by") or ""),
            "pushed": bool(r.get("pushed_at")),
            "push_ok": bool(r.get("push_ok")),
        })
    return out


def _exhibition_interval_s(cur) -> float:
    """展厅巡检期望周期（秒），跟随平台下发的 app_config。

    netmap 原来把巡检主机阈值写死 300 秒：平台一旦把巡检间隔调成 60 分钟
    （app_config.interval_exhibition / exh_interval_minutes），主机每轮都会被
    判成「采集滞后」黄色节点 —— 那不是告警，却让整网架构多出一个假数。
    读不到配置时回退 300 秒，保持旧行为。
    """
    try:
        rows = _rows(cur, "SELECT k, v FROM app_config "
                          "WHERE k IN ('interval_exhibition','exh_interval_minutes')")
        conf = {}
        for r in rows or []:
            try:
                conf[str(r.get("k"))] = float(r.get("v"))
            except (TypeError, ValueError):
                continue
        mins = conf.get("interval_exhibition") or conf.get("exh_interval_minutes") or 0
        if mins > 0:
            return max(60.0, mins * 60.0)
    except Exception:
        pass
    return 300.0


def _chan_status(ch, expect_s: float) -> str:
    """通道健康：最近跑过（且间隔内有成功）= 正常；跑过但超期 = 警告；没记录 = 未知。"""
    if not ch or ch.get("age_s") is None:
        return "unknown"
    return "ok" if ch["age_s"] <= expect_s * 2.5 else "warn"


# --------------------------------------------------------------------------
# 组装
# --------------------------------------------------------------------------
def _sw_node(row, layer) -> dict:
    role = row.get("role") or ""
    ok = row.get("reach_ok")
    st = _status_of_switch(ok)
    text = ("平台 ping 通（%s ms）" % row["reach_ms"]) if (ok == 1 and row.get("reach_ms") is not None) \
        else ("平台 ping 通" if ok == 1 else ("平台 ping 不通" if ok == 0 else "未做可达性探测"))
    return {
        "id": "sw:%s" % row.get("ip"), "kind": "switch", "layer": layer,
        "did": row.get("device_id"),
        "shape": ("fw" if layer == "edge" else "core" if layer == "core"
                  else "ac" if layer == "dist" and "AC" in role.upper() else
                  "dist" if layer == "dist" else "access"),
        "name": row.get("name") or row.get("ip"), "sub": row.get("ip") or "",
        "ip": row.get("ip") or "", "role": role, "domain": "switch",
        "location": row.get("location") or "", "status": st, "status_text": text,
        "meta": {"型号": row.get("model") or "-", "角色": role,
                 "位置": row.get("location") or "-",
                 "接入终端": row.get("access"), "MAC 表项": row.get("fdb"),
                 "可达延迟": ("%s ms" % row["reach_ms"]) if row.get("reach_ms") is not None else "-",
                 "探测时间": str(row.get("reach_at") or "-"),
                 "设备状态": row.get("status_text") or "-"},
    }


def _ep_node(row, dom, access, fallback_sw) -> tuple:
    """终端节点 + 它到交换机的接入关系 -> (node, link 或 None)。"""
    ip = str(row.get("host") or "")
    name = row.get("name") or ip or row.get("code")
    st = _norm_status(row.get("status"))
    texts = {"ok": "在线正常", "warn": "有告警", "bad": "异常", "offline": "离线",
             "unknown": "无状态"}
    meta = {"域": DOMAIN_CN.get(dom, dom), "位置": row.get("location") or "-",
            "最近采集": str(row.get("last_seen") or "-")}
    hit = access.get(ip)
    link, inferred = None, False
    if hit and hit.get("sw_ip"):
        meta.update({"接入交换机": hit.get("sw_name") or hit.get("sw_code") or hit.get("sw_ip"),
                     "接入端口": hit.get("port") or "-", "VLAN": hit.get("vlan") or "-",
                     "定位来源": "交换机 MAC 表实测"})
        sw_ip = str(hit["sw_ip"])
    elif fallback_sw:
        meta.update({"接入交换机": "未定位（按域推断）", "接入端口": "-", "VLAN": "-",
                     "定位来源": "按域推断"})
        sw_ip, inferred = fallback_sw, True
    else:
        sw_ip = None
    node = {"id": "ep:%s:%s" % (dom, row.get("id")), "kind": "endpoint", "layer": "end",
            "did": row.get("id"),
            "shape": ("server" if dom == "server" else
                      "screen" if dom == "exhibition" else "acpanel"),
            "name": name, "sub": ip, "ip": ip, "role": row.get("role") or "",
            "domain": dom, "location": row.get("location") or "",
            "status": st, "status_text": (row.get("status_text") or texts.get(st, ""))[:60],
            "meta": meta}
    if sw_ip:
        link = {"id": "acc:%s->%s" % (node["id"], sw_ip), "a": "sw:%s" % sw_ip,
                "b": node["id"], "kind": "access", "state": "up" if st == "ok" else "warn",
                "inferred": inferred,
                "label": "" if inferred else " %s" % (hit.get("port") or "")}
    return node, link


def _cloud_nodes(chans, cache, alert_push) -> list:
    """云/互联网侧节点：状态来自真实通道运行情况，不做臆测。"""
    bot = (_CONF.get("bot") or {}).get("llm") or {}
    ac = chans.get("ac") or {}
    ding = ((_CONF.get("dingtalk") or {}).get("robot_name") or "钉钉群机器人")
    wans = cache.get("wans") or []
    wan_txt = "、".join("%s %s%%" % (w.get("if"), w.get("usage")) for w in wans) or "无出口数据"
    out = [
        {"id": "cl:internet", "kind": "cloud", "layer": "cloud", "shape": "cloud",
         "name": "公网 / 运营商出口", "sub": wan_txt, "ip": "", "domain": "cloud",
         "role": "Internet", "status": ("ok" if wans else "unknown"),
         "status_text": ("出口实时利用率：%s" % wan_txt) if wans else "未取到出口接口数据",
         "meta": {"出口接口": ", ".join(w.get("if") or "" for w in wans) or "-",
                  "利用率": wan_txt, "数据时间": cache.get("ts") or "-"}},
        {"id": "cl:tencent", "kind": "cloud", "layer": "cloud", "shape": "cloud",
         "name": "腾讯云 TokenHub", "sub": "AI 助手（%s）" % (bot.get("model") or "-"),
         "ip": "", "domain": "cloud", "role": "大模型服务",
         "status": "unknown",
         "status_text": "仅配置就绪，平台未做健康探测",
         "meta": {"用途": "告警问答 / 运维助手", "模型": bot.get("model") or "-",
                  "地址": bot.get("base_url") or "-"}},
        {"id": "cl:dingtalk", "kind": "cloud", "layer": "cloud", "shape": "cloud",
         "name": ding, "sub": "告警推送 + 机器人问答",
         "ip": "", "domain": "cloud", "role": "IM 通道",
         "status": ("ok" if alert_push else "unknown"),
         "status_text": ("最近一次推送成功：%s" % alert_push) if alert_push else "暂无推送记录",
         "meta": {"最近推送成功": alert_push or "-",
                  "用途": "告警卡片 / 日报 / 机器人问答"}},
    ]
    return out


def _cluster_nodes(ac_rows, cache, ac_sw) -> list:
    """聚合节点：空调面板（云纳管）与无线终端（经 AC）—— 数量大，画成一个可点开的块。"""
    out = []
    if False:      # 空调域已下线（2026-09-28）
        ok = sum(1 for r in ac_rows if _norm_status(r.get("status")) == "ok")
        bad = len(ac_rows) - ok
        out.append({"id": "cluster:ac", "kind": "cluster", "layer": "end", "shape": "cluster",
                    "name": "空调面板 %d 台" % len(ac_rows), "sub": "示例云云纳管",
                    "ip": "", "domain": "ac", "role": "空调面板(示例云)",
                    "status": ("ok" if bad == 0 else ("warn" if ok else "bad")),
                    "status_text": "在线 %d / %d" % (ok, len(ac_rows)),
                    "meta": {"总数": len(ac_rows), "在线": ok, "非正常": bad,
                             "纳管方式": "示例云门户（ac-monitor 抓取，无 LAN 直连）",
                             "名单": "、".join((r.get("name") or "")[:14] for r in ac_rows[:12])
                                     + ("…" if len(ac_rows) > 12 else "")},
                    "expand": [{"name": r.get("name"), "status": _norm_status(r.get("status")),
                                "text": r.get("status_text") or "",
                                "location": r.get("location") or ""} for r in ac_rows]})
    wlan = int(cache.get("wlan") or 0)
    if wlan:
        out.append({"id": "cluster:wlan", "kind": "cluster", "layer": "end", "shape": "cluster",
                    "name": "无线终端 %d 个" % wlan, "sub": "经 AC 控制器接入",
                    "ip": ac_sw or "", "domain": "switch", "role": "无线客户端",
                    "status": "unknown", "status_text": "AC 客户端表统计（在线数随人走动）",
                    "meta": {"在线客户端": wlan, "统计时间": cache.get("ts") or "-",
                             "说明": "由交换机的 MAC 表只在汇聚/上联口学到 → 判定为无线终端，"
                                     "接入点按 AC 的客户端表显示"}})
    return out


def _mgmt_nodes(chans, exhib_interval_s: float = 300.0) -> list:
    """管理面主机：平台自己 + 展厅大屏巡检主机（信息来自配置与采集记录）。"""
    ex = (_CONF.get("exhibition_api") or {})
    base = str(ex.get("base_url") or "")
    host = base.split("//")[-1].split("/")[0].split(":")[0] if base else ""
    ex_ch = chans.get("exhibition") or {}
    out = [{"id": "mgmt:platform", "kind": "mgmt", "layer": "end", "shape": "mgmt",
            "name": "统一运维平台（本机）", "sub": _CONF.get("platform_url") or "本平台",
            "ip": _local_ip(), "domain": "switch", "role": "运维平台 + ac-monitor",
            "status": "ok", "status_text": "当前页面所在主机",
            "meta": {"说明": "Web 门户 + 采集调度 + 钉钉告警",
                     "监听端口": str(_CONF.get("listen_port") or 8080)}}]
    if host:
        out.append({"id": "mgmt:exhib", "kind": "mgmt", "layer": "end", "shape": "mgmt",
                    "name": "展厅大屏巡检主机", "sub": host, "ip": host,
                    "domain": "exhibition", "role": "VNC 巡检 + 报表服务",
                    "status": _chan_status(ex_ch, exhib_interval_s),
                    "status_text": ("展厅巡检最近运行 %s（周期 %d 分钟）"
                                    % (ex_ch.get("last") or "-",
                                       int(exhib_interval_s / 60)))
                                   if ex_ch else "无巡检记录",
                    "meta": {"巡检对象": "25 块展厅大屏（RealVNC 截图 + 自动恢复）",
                             "报表": ex.get("report_url") or "-",
                             "巡检周期": "%d 分钟" % int(exhib_interval_s / 60),
                             "最近巡检": ex_ch.get("last") or "-",
                             "近 2 天运行": ex_ch.get("runs"), "错误计数": ex_ch.get("errors")}})
    return out


def _local_ip() -> str:
    """本机内网 IP（平台自己的地址）。"""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("198.51.100.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:                                        # noqa: BLE001
        return ""


def build(doms=("exhibition", "server"), alert_doms=None) -> dict:
    """整网架构数据 -> {layers, nodes, links, stats, channels, generated_at}。

    读不到库不抛异常（页面照样能开，只是图空）—— 架构图不该因为某个查询失败就 500。
    """
    doms = tuple(d for d in (doms or ()) if d in DOMAIN_CN)
    # 告警台账的统计域单独传：告警中心按 DOMAIN_CN 全部可读域取数，
    # 而拓扑端点只画 exhibition/server，两者不能混用同一个 doms。
    adoms = tuple(d for d in ((alert_doms if alert_doms is not None else doms) or ())
                  if d in DOMAIN_CN)
    nodes, links = [], []
    stats = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
             "active_alerts": 0, "acked_alerts": 0}
    chans, cache = {}, {}
    node_alerts = {}                # device_id -> [未恢复告警明细]，供节点详情面板
    exh_interval_s = 300.0          # 读不到 app_config 时回退到旧的 5 分钟
    try:
        with conn() as c, c.cursor() as cur:
            sw_rows = _switches(cur)
            lk_rows = _links(cur)
            ep_rows = _endpoints(cur, doms)
            access = _access_map(cur)
            chans = _channels(cur)
            exh_interval_s = _exhibition_interval_s(cur)
            alert_push = _last_alert_push(cur)
            # 与 /alerts 同源的告警台账条数（查询失败也不影响出图，默认 0）
            stats.update(_active_alert_counts(cur, adoms))
            # 节点详情面板要展示的告警明细（按 device_id 关联）
            node_alerts = _node_alerts(cur, adoms)
            ac_sw = ""
            for r in sw_rows:
                if r.get("reach_ok") == 1 and str(r.get("role") or "").find("AC") >= 0:
                    ac_sw = str(r.get("ip"))
            cache = _cache_bits()

            # ① 交换机层
            # 注意：索引键必须和引用处一致 —— 下面几处都用「sw:<ip>」查，
            # 这里当初写成裸 IP，结果骨干链路/管理面/无线的连线全被静默跳过（已踩）。
            sw_ids = {}
            for r in sw_rows:
                layer = switch_layer(r.get("role"))
                n = _sw_node(r, layer)
                nodes.append(n)
                sw_ids[n["id"]] = n
            # ② 交换机互连（真实链路）
            for l in lk_rows:
                a, b = "sw:%s" % l.get("a"), "sw:%s" % l.get("b")
                if a not in sw_ids or b not in sw_ids:
                    continue
                a2b, b2a = l.get("a2b_ok"), l.get("b2a_ok")
                if a2b is None or b2a is None:
                    state = "unknown"
                elif a2b == 1 and b2a == 1:
                    state = "up"
                else:
                    state = "down"
                links.append({"id": "bb:%s-%s" % (l.get("a"), l.get("b")), "a": a, "b": b,
                              "kind": "backbone", "state": state,
                              "a_port": l.get("a_port") or "", "b_port": l.get("b_port") or "",
                              "a2b_ms": l.get("a2b_ms"), "b2a_ms": l.get("b2a_ms"),
                              "tested_at": str(l.get("tested_at") or ""),
                              "label": ""})
            # ③ 终端 + 接入关系
            ac_rows = []
            fallback_cache = {}
            for r in ep_rows:
                dom = str(r.get("domain"))
                fb = fallback_cache.get(dom)
                if fb is None:
                    fb = _pick_fallback(sw_rows, dom)
                    fallback_cache[dom] = fb
                n, lk = _ep_node(r, dom, access, fb)
                nodes.append(n)
                if lk:
                    links.append(lk)
            # ④ 管理面
            for n in _mgmt_nodes(chans, exh_interval_s):
                nodes.append(n)
                hit = access.get(n["ip"])
                target = str(hit["sw_ip"]) if (hit and hit.get("sw_ip")) else \
                    _pick_fallback(sw_rows, "switch")
                if target and ("sw:%s" % target) in sw_ids:
                    links.append({"id": "acc:%s->%s" % (n["id"], target), "a": "sw:%s" % target,
                                  "b": n["id"], "kind": "access",
                                  "state": "up" if n["status"] == "ok" else "warn",
                                  "inferred": not bool(hit),
                                  "label": (" %s" % hit.get("port")) if hit else ""})
            # ⑤ 云 / 聚合块
            for n in _cloud_nodes(chans, cache, alert_push):
                nodes.append(n)
            for n in _cluster_nodes(ac_rows, cache, ac_sw):
                nodes.append(n)
                if n["id"] == "cluster:ac":
                    links.append({"id": "cloud:sibei-ac", "a": "cl:sibei", "b": n["id"],
                                  "kind": "cloud", "state": "up", "label": "云纳管"})
                    if "mgmt:platform" in [x["id"] for x in nodes]:
                        links.append({"id": "cloud:plat-sibei", "a": "mgmt:platform",
                                      "b": "cl:sibei", "kind": "cloud", "state": "up",
                                      "label": "抓取"})
                else:
                    acn = "sw:%s" % ac_sw if ac_sw else ""
                    if acn in sw_ids:
                        links.append({"id": "cloud:ac-wlan", "a": acn, "b": n["id"],
                                      "kind": "access", "state": "up", "label": "SSID 接入"})
            # ⑥ 出口链路：防火墙 ↔ 公网
            fw = next((x for x in nodes if x["layer"] == "edge"), None)
            if fw:
                links.append({"id": "cloud:fw-net", "a": fw["id"], "b": "cl:internet",
                              "kind": "cloud", "state": "up" if cache.get("wans") else "unknown",
                              "label": "、".join(w.get("if") or "" for w in cache.get("wans")[:2])})
            # ⑦ 平台 → 钉钉 / 腾讯云（管理/数据通道）
            for cid, lb in (("cl:dingtalk", "告警推送"), ("cl:tencent", "问答调用")):
                if any(x["id"] == cid for x in nodes) and any(x["id"] == "mgmt:platform" for x in nodes):
                    links.append({"id": "cloud:plat-%s" % cid, "a": "mgmt:platform", "b": cid,
                                  "kind": "cloud", "state": "up", "label": lb})
            # ⑧ 展厅巡检主机 → 展厅汇聚（VNC 管理通道，一条线代表 25 块屏）
            ex = next((x for x in nodes if x["id"] == "mgmt:exhib"), None)
            show_sw = _pick_fallback(sw_rows, "exhibition")
            if ex and show_sw and ("sw:%s" % show_sw) in sw_ids:
                links.append({"id": "mgmt:vnc", "a": ex["id"], "b": "sw:%s" % show_sw,
                              "kind": "mgmt", "state": "up",
                              "label": "VNC 巡检 %d 屏"
                                       % sum(1 for x in nodes if x.get("domain") == "exhibition"
                                             and x["kind"] == "endpoint")})
    except Exception as e:                                   # noqa: BLE001
        print("[netmap] 组装失败（返回空图）：%s" % e)
        stats["error"] = "%s: %s" % (type(e).__name__, e)

    # 把未恢复告警明细挂到对应节点（3D 点击详情用）。统一在这里挂，
    # 避免每个 nodes.append 处都重复一次关联逻辑。
    if node_alerts:
        for n in nodes:
            did = n.get("did")
            if did is None:
                continue
            hits = node_alerts.get(int(did)) or []
            if hits:
                n["alerts"] = hits

    # 统计
    per_layer = {}
    for n in nodes:
        d = per_layer.setdefault(n["layer"], {"total": 0, "ok": 0, "bad": 0, "warn": 0,
                                             "unknown": 0})
        d["total"] += 1
        d[n["status"]] = d.get(n["status"], 0) + 1
    bb = [l for l in links if l["kind"] == "backbone"]
    acc = [l for l in links if l["kind"] == "access"]
    stats.update({
        "nodes": len(nodes), "links": len(links), "per_layer": per_layer,
        "abnormal": sum(1 for n in nodes if n["status"] in ("bad", "offline")),
        "warn": sum(1 for n in nodes if n["status"] == "warn"),
        "ok": sum(1 for n in nodes if n["status"] == "ok"),
        "unknown": sum(1 for n in nodes if n["status"] == "unknown"),
        "backbone": {"total": len(bb), "up": sum(1 for l in bb if l["state"] == "up"),
                     "down": sum(1 for l in bb if l["state"] == "down"),
                     "unknown": sum(1 for l in bb if l["state"] == "unknown")},
        "access_located": sum(1 for l in acc if not l.get("inferred")),
        "access_total": len(acc),
        "channels": {k: {"last": (chans.get(k) or {}).get("last") or "",
                         "age_s": (chans.get(k) or {}).get("age_s"),
                         "runs": (chans.get(k) or {}).get("runs"),
                         "errors": (chans.get(k) or {}).get("errors"),
                         "cn": cn, "how": how}
                     for k, cn, how in CHANNELS},
        "cache_ts": cache.get("ts") or "",
        "cache_age": cache.get("age"),
    })
    return {"layers": [{"id": i, "name": LAYER_CN[i], "icon": LAYER_ICON[i],
                        "desc": LAYER_DESC[i]} for i in LAYER_IDS],
            "nodes": nodes, "links": links, "stats": stats,
            "domains": {d: DOMAIN_CN[d] for d in doms}}


def _pick_fallback(sw_rows, dom) -> str:
    """endpoint_access 没定位到时，按域挑一台「归属交换机」画推断线。"""
    key = FALLBACK_ROLE.get(dom) or FALLBACK_ROLE.get("switch")
    for r in sw_rows:
        if key in str(r.get("role") or ""):
            return str(r.get("ip"))
    for r in sw_rows:
        if switch_layer(r.get("role")) == "core":
            return str(r.get("ip"))
    return str(sw_rows[0].get("ip")) if sw_rows else ""
