# -*- coding: utf-8 -*-
"""arp 页「对外流量排名」加"流量"列：显示每个 IP 每秒流量（Mb/s）。

数据源：接入交换机端口 SNMP ifHCInOctets 两轮差值 / 间隔（终端独享接入端口，
即该 IP 的真实每秒流量；无线客户端不经过接入交换机端口，显示 "-"）。
"""
import io, os, sys, time

MT = "/opt/mon-platform/mon_traffic.py"
APP = "/opt/mon-platform/app.py"


def read(p):
    with io.open(p, encoding="utf-8") as f:
        return f.read()


def backup(p):
    bak = "%s.bak-arprate-%d" % (p, int(time.time()))
    with io.open(bak, "w", encoding="utf-8") as f:
        f.write(read(p))
    return bak


def sub1(src, old, new, tag):
    n = src.count(old)
    assert n == 1, "%s: 期望命中 1 处，实际 %d" % (tag, n)
    return src.replace(old, new)


# ============================ mon_traffic.py ============================
mt = read(MT)

# 1) OID 常量 + 正则
mt = sub1(mt,
    'IFNAME_OID = "203.0.113.1.203.0.113.1.1.1.1"\n',
    'IFNAME_OID = "203.0.113.1.203.0.113.1.1.1.1"\n'
    'INOCT_OID = "203.0.113.1.203.0.113.1.1.1.6"          # ifHCInOctets: 64 位入向字节累计（算每秒流量）\n',
    "mt.oid")

mt = sub1(mt,
    '_IFNAME_RE = re.compile(r"\\.?1\\.3\\.6\\.1\\.2\\.1\\.31\\.1\\.1\\.1\\.1\\.(\\d+)\\s*=\\s*\\S+:\\s*(.+)$")\n',
    '_IFNAME_RE = re.compile(r"\\.?1\\.3\\.6\\.1\\.2\\.1\\.31\\.1\\.1\\.1\\.1\\.(\\d+)\\s*=\\s*\\S+:\\s*(.+)$")\n'
    '_INOCT_RE = re.compile(r"\\.?1\\.3\\.6\\.1\\.2\\.1\\.31\\.1\\.1\\.1\\.6\\.(\\d+)\\s*=\\s*\\S+:\\s*(\\d+)")\n',
    "mt.re")

# 2) switch_fdb: 采集 ifHCInOctets 并返回
mt = sub1(mt,
    "    for line in _snmp_walk(FDB_OID, ip, timeout=FDB_TIMEOUT):\n",
    "    in_oct = {}\n"
    "    for line in _snmp_walk(INOCT_OID, ip, timeout=max(10, FDB_TIMEOUT // 3)):\n"
    "        m = _INOCT_RE.match(line.strip())\n"
    "        if m:\n"
    "            in_oct[int(m.group(1))] = int(m.group(2))\n"
    "    for line in _snmp_walk(FDB_OID, ip, timeout=FDB_TIMEOUT):\n",
    "mt.walk")

mt = sub1(mt,
    '    return {"fdb": fdb, "uplinks": uplinks, "peers": peers, "neighbors": neighbors}\n',
    '    return {"fdb": fdb, "uplinks": uplinks, "peers": peers, "neighbors": neighbors,\n'
    '            "in_oct": in_oct}\n',
    "mt.ret")

# 3) locate_access: 占位补 in_oct、index 带 port_idx、返回 tables
mt = sub1(mt,
    '                tables[s["ip"]] = {"fdb": {}, "uplinks": set()}\n',
    '                tables[s["ip"]] = {"fdb": {}, "uplinks": set(), "in_oct": {}}\n',
    "mt.placeholder")

mt = sub1(mt,
    '            index.setdefault(mac, []).append({\n'
    '                "sw": s, "port": v["port"], "vlan": v["vlan"], "n": v["n"],\n'
    '                "uplink": v["port_idx"] in (t.get("uplinks") or set()),\n'
    '                "peer": peers.get(v["port_idx"], ""),\n'
    '            })\n',
    '            index.setdefault(mac, []).append({\n'
    '                "sw": s, "port": v["port"], "port_idx": v["port_idx"],\n'
    '                "vlan": v["vlan"], "n": v["n"],\n'
    '                "uplink": v["port_idx"] in (t.get("uplinks") or set()),\n'
    '                "peer": peers.get(v["port_idx"], ""),\n'
    '            })\n',
    "mt.index")

mt = sub1(mt,
    '    return {"by_mac": by_mac, "wlan": wlan, "links": links, "per_switch": per_switch,\n'
    '            "stats": {"switches": len(switches), "entries": total_entries,\n'
    '                      "located": len(by_mac), "wlan": len(wlan), "links": len(links)}}\n',
    '    return {"by_mac": by_mac, "wlan": wlan, "links": links, "per_switch": per_switch,\n'
    '            "tables": tables,\n'
    '            "stats": {"switches": len(switches), "entries": total_entries,\n'
    '                      "located": len(by_mac), "wlan": len(wlan), "links": len(links)}}\n',
    "mt.ret2")

# 4) collect(): 算接入端口每秒速率
mt = sub1(mt,
    '    loc = locate_access(errs)\n'
    '    lmap = loc["by_mac"]\n'
    '    wlmap = loc.get("wlan") or {}\n',
    '    loc = locate_access(errs)\n'
    '    lmap = loc["by_mac"]\n'
    '    wlmap = loc.get("wlan") or {}\n'
    '\n'
    '    # —— 接入端口每秒流量：ifHCInOctets 两轮差值 / 间隔（bps）——\n'
    '    try:\n'
    '        _prev, _ = read_cache()\n'
    '    except Exception:                                      # noqa: BLE001\n'
    '        _prev = None\n'
    '    prev_ctrs = (_prev or {}).get("_port_counters") or {}\n'
    '    prev_cts = float((_prev or {}).get("_counter_ts") or 0)\n'
    '    now_ctrs = {}\n'
    '    for _swip, _t in (loc.get("tables") or {}).items():\n'
    '        _io = _t.get("in_oct") or {}\n'
    '        if _io:\n'
    '            now_ctrs[_swip] = {str(k): v for k, v in _io.items()}\n'
    '    now_cts = time.time()\n'
    '    port_rate = {}\n'
    '    if prev_ctrs and prev_cts and now_cts and now_cts > prev_cts + 5:\n'
    '        for _swip, _cur in now_ctrs.items():\n'
    '            _old = prev_ctrs.get(_swip) or {}\n'
    '            for _is, _v in _cur.items():\n'
    '                _ov = _old.get(_is)\n'
    '                if _ov is None:\n'
    '                    continue\n'
    '                _dv = _v - _ov\n'
    '                if _dv <= 0:            # 计数器回绕 / 设备重启，本轮跳过\n'
    '                    continue\n'
    '                port_rate[(_swip, int(_is))] = _dv * 8.0 / (now_cts - prev_cts)\n',
    "mt.rate")

# 5) top row 加 rate_mbps
mt = sub1(mt,
    '        top.append(row)\n',
    '        # 每秒流量（Mb/s）：仅「定位到接入交换机末端口」的有线终端有值\n'
    '        _rate = None\n'
    '        if not row.get("wifi") and hit and not hit.get("uplink"):\n'
    '            _bps = port_rate.get((hit["sw"].get("ip"), hit.get("port_idx")))\n'
    '            if _bps is not None:\n'
    '                _rate = _bps / 1e6\n'
    '        row["rate_mbps"] = _rate\n'
    '        top.append(row)\n',
    "mt.row")

# 6) collect 返回值带上计数器快照（下一轮算差值用）
mt = sub1(mt,
    '        "top": top,\n',
    '        "top": top,\n'
    '        "_port_counters": now_ctrs,\n'
    '        "_counter_ts": now_cts,\n',
    "mt.data")

with io.open(MT, "w", encoding="utf-8") as f:
    f.write(mt)
print("[OK] mon_traffic.py patched")

# ============================ app.py ============================
ap = read(APP)

# 1) 速率格式化 helper（放在 _arp_inner 定义前）
ap = sub1(ap,
    'def _arp_inner(data, age) -> str:\n',
    'def _arp_rate_txt(r) -> str:\n'
    '    """接入端口每秒流量（Mb/s）。无线 / 未定位到接入端口的终端无此数据。"""\n'
    '    v = r.get("rate_mbps")\n'
    '    if v is None:\n'
    '        return "<span class=\'muted\' title=\'无线终端或未定位到接入端口，无端口速率数据\'>-</span>"\n'
    '    if v < 0.1:\n'
    '        return "&lt;0.1 Mb/s"\n'
    '    return "%.1f Mb/s" % v\n'
    '\n'
    '\n'
    'def _arp_inner(data, age) -> str:\n',
    "app.helper")

# 2) top_rows 增加流量单元格
ap = sub1(ap,
    '        top_rows += (\n'
    '            "<tr><td>%d</td><td>%s</td><td>%s</td>"\n'
    '            "<td class=\'mono\'>%s<div class=\'mono muted\' style=\'font-size:11.5px\'>%s</div></td>"\n'
    '            "<td>%d</td><td class=\'muted\'>%d</td>"\n'
    '            "<td class=\'muted mono\'>%s</td>"\n'
    '            "<td><span class=\'tpbar\'><i style=\'width:%d%%\'></i></span>%s%%</td></tr>"\n'
    '            % (i, who, sw_cell(r), _e(r["ip"]), _e(r["mac"]),\n'
    '               r["sessions"], r["dsts"], _e(r["ports"] or "-"), bar, r["pct"]))\n',
    '        top_rows += (\n'
    '            "<tr><td>%d</td><td>%s</td><td>%s</td>"\n'
    '            "<td class=\'mono\'>%s<div class=\'mono muted\' style=\'font-size:11.5px\'>%s</div></td>"\n'
    '            "<td>%d</td><td class=\'muted\'>%d</td>"\n'
    '            "<td class=\'muted mono\'>%s</td>"\n'
    '            "<td class=\'mono\'>%s</td>"\n'
    '            "<td><span class=\'tpbar\'><i style=\'width:%d%%\'></i></span>%s%%</td></tr>"\n'
    '            % (i, who, sw_cell(r), _e(r["ip"]), _e(r["mac"]),\n'
    '               r["sessions"], r["dsts"], _e(r["ports"] or "-"),\n'
    '               _arp_rate_txt(r), bar, r["pct"]))\n',
    "app.row")

# 3) 表头加"流量"列 + 宽度微调 + colspan 8->9
ap = sub1(ap,
    '    top_tbl = ("<table><thead><tr><th style=\'width:3%\'>#</th><th style=\'width:15%\'>使用人</th>"\n'
    '               "<th style=\'width:19%\'>接入交换机 / 接入点</th>"\n'
    '               "<th style=\'width:15%\'>内网 IP / MAC</th>"\n'
    '               "<th style=\'width:8%\'>对外会话</th><th style=\'width:8%\'>目的 IP 数</th>"\n'
    '               "<th style=\'width:18%\'>主要目的端口</th><th>占比</th></tr></thead><tbody>"\n'
    '               f"{top_rows or \'<tr><td colspan=8 class=muted>暂无数据</td></tr>\'}"\n',
    '    top_tbl = ("<table><thead><tr><th style=\'width:3%\'>#</th><th style=\'width:14%\'>使用人</th>"\n'
    '               "<th style=\'width:18%\'>接入交换机 / 接入点</th>"\n'
    '               "<th style=\'width:13%\'>内网 IP / MAC</th>"\n'
    '               "<th style=\'width:7%\'>对外会话</th><th style=\'width:7%\'>目的 IP 数</th>"\n'
    '               "<th style=\'width:16%\'>主要目的端口</th>"\n'
    '               "<th style=\'width:10%\'>流量</th>"\n'
    '               "<th style=\'width:11%\'>占比</th></tr></thead><tbody>"\n'
    '               f"{top_rows or \'<tr><td colspan=9 class=muted>暂无数据</td></tr>\'}"\n',
    "app.head")

# 4) hintbox 加一句流量列说明（接在"完整采集耗时"那句后面）
ap = sub1(ap,
    '            f"并立即检测实时内容（约 15 秒），有变更自动加载；后台每 "\n'
    '            f"{mon_traffic.CACHE_TTL // 60} 分钟也会完整采集一次。<br>"\n',
    '            f"并立即检测实时内容（约 15 秒），有变更自动加载；后台每 "\n'
    '            f"{mon_traffic.CACHE_TTL // 60} 分钟也会完整采集一次。<br>"\n'
    '            f"「流量」列 = 该 IP 接入交换机端口的实测每秒速率（两轮采集的入向字节差值，"\n'
    '            f"单位 Mb/s）；无线客户端不经过接入端口，显示 -。<br>"\n',
    "app.hint")

with io.open(APP, "w", encoding="utf-8") as f:
    f.write(ap)
print("[OK] app.py patched")

import ast
for p in (MT, APP):
    ast.parse(io.open(p, encoding="utf-8").read())
print("[OK] ast.parse both files")
