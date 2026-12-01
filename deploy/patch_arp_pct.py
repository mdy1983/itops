# -*- coding: utf-8 -*-
"""修复 arp 页「占比高但流量不高」：
1) 流量改为端口双向字节（ifHCInOctets + ifHCOutOctets），修正只算上行导致的低估；
2) 占比列改为「流量占比」（按 Mb/s 归一化），灰色小字保留会话占比（排名依据）；
3) 计数器加口径版本 CTR_VER，避免旧缓存（仅入向）与新口径混算产生假高流速。
"""
import io, os, time, ast

ROOT = os.environ.get("ARP_PATCH_ROOT", "/opt/mon-platform")
MT = os.path.join(ROOT, "mon_traffic.py")
APP = os.path.join(ROOT, "app.py")


def read(p):
    with io.open(p, encoding="utf-8") as f:
        return f.read()


def bak(p):
    b = "%s.bak-arppct-%d" % (p, int(time.time()))
    with io.open(b, "w", encoding="utf-8") as f:
        f.write(read(p))
    print("[BAK]", b)


def sub1(src, old, new, tag):
    n = src.count(old)
    assert n == 1, "%s: 期望 1 处，实际 %d" % (tag, n)
    return src.replace(old, new)


# ------------------------- mon_traffic.py -------------------------
mt = read(MT)
bak(MT)

mt = sub1(mt,
    'INOCT_OID = "203.0.113.1.203.0.113.1.1.1.6"          # ifHCInOctets: 64 位入向字节累计（算每秒流量）\n',
    'INOCT_OID = "203.0.113.1.203.0.113.1.1.1.6"          # ifHCInOctets：端口入向（终端上行）字节累计\n'
    'OUTOCT_OID = "203.0.113.1.203.0.113.1.1.1.10"        # ifHCOutOctets：端口出向（终端下行）字节累计\n'
    'CTR_VER = 2                                     # 计数器口径版本：2=入+出双向合计（1=仅入向，已废弃）\n',
    "mt.oid")

mt = sub1(mt,
    '_INOCT_RE = re.compile(r"\\.?1\\.3\\.6\\.1\\.2\\.1\\.31\\.1\\.1\\.1\\.6\\.(\\d+)\\s*=\\s*\\S+:\\s*(\\d+)")\n',
    '_INOCT_RE = re.compile(r"\\.?1\\.3\\.6\\.1\\.2\\.1\\.31\\.1\\.1\\.1\\.6\\.(\\d+)\\s*=\\s*\\S+:\\s*(\\d+)")\n'
    '_OUTOCT_RE = re.compile(r"\\.?1\\.3\\.6\\.1\\.2\\.1\\.31\\.1\\.1\\.1\\.10\\.(\\d+)\\s*=\\s*\\S+:\\s*(\\d+)")\n',
    "mt.re")

mt = sub1(mt,
    '    in_oct = {}\n'
    '    for line in _snmp_walk(INOCT_OID, ip, timeout=max(10, FDB_TIMEOUT // 3)):\n'
    '        m = _INOCT_RE.match(line.strip())\n'
    '        if m:\n'
    '            in_oct[int(m.group(1))] = int(m.group(2))\n',
    '    in_oct = {}\n'
    '    for line in _snmp_walk(INOCT_OID, ip, timeout=max(10, FDB_TIMEOUT // 3)):\n'
    '        m = _INOCT_RE.match(line.strip())\n'
    '        if m:\n'
    '            in_oct[int(m.group(1))] = int(m.group(2))\n'
    '    out_oct = {}\n'
    '    for line in _snmp_walk(OUTOCT_OID, ip, timeout=max(10, FDB_TIMEOUT // 3)):\n'
    '        m = _OUTOCT_RE.match(line.strip())\n'
    '        if m:\n'
    '            out_oct[int(m.group(1))] = int(m.group(2))\n'
    '    # 端口双向字节合计 = 该终端上行 + 下行（真实每秒流量）\n'
    '    octets = {k: v + out_oct.get(k, 0) for k, v in in_oct.items()}\n',
    "mt.walk")

mt = sub1(mt,
    '            "in_oct": in_oct}\n',
    '            "octets": octets}\n',
    "mt.ret")

mt = sub1(mt,
    '                tables[s["ip"]] = {"fdb": {}, "uplinks": set(), "in_oct": {}}\n',
    '                tables[s["ip"]] = {"fdb": {}, "uplinks": set(), "octets": {}}\n',
    "mt.ph")

mt = sub1(mt,
    '    prev_ctrs = (_prev or {}).get("_port_counters") or {}\n'
    '    prev_cts = float((_prev or {}).get("_counter_ts") or 0)\n',
    '    # 口径版本不一致（旧缓存只有入向）时丢弃，避免混算产生虚高速率\n'
    '    _ver_ok = (_prev or {}).get("_counter_ver") == CTR_VER\n'
    '    prev_ctrs = ((_prev or {}).get("_port_counters") or {}) if _ver_ok else {}\n'
    '    prev_cts = float((_prev or {}).get("_counter_ts") or 0) if _ver_ok else 0\n',
    "mt.ver")

mt = sub1(mt,
    '        _io = _t.get("in_oct") or {}\n',
    '        _io = _t.get("octets") or {}\n',
    "mt.get")

mt = sub1(mt,
    '        "_counter_ts": now_cts,\n',
    '        "_counter_ts": now_cts,\n'
    '        "_counter_ver": CTR_VER,\n',
    "mt.data")

with io.open(MT, "w", encoding="utf-8") as f:
    f.write(mt)
print("[OK] mon_traffic.py patched")

# ------------------------- app.py -------------------------
ap = read(APP)
bak(APP)

ap = sub1(ap,
    'def _arp_inner(data, age) -> str:\n',
    'def _arp_pct_txt(r, fpct) -> str:\n'
    '    """流量占比（主数字，按 Mb/s 归一化）+ 会话占比（灰色小字，排名依据）。"""\n'
    '    main = ("<span class=\'muted\' title=\'无端口速率数据\'>-</span>" if fpct is None\n'
    '            else "%.1f%%" % fpct)\n'
    '    return (main + "<div class=\'muted\' style=\'font-size:11px\'>会话 %s%%</div>"\n'
    '            % (r.get("pct") or 0))\n'
    '\n'
    '\n'
    'def _arp_inner(data, age) -> str:\n',
    "app.helper")

ap = sub1(ap,
    '    top_rows = ""\n'
    '    for i, r in enumerate(top, 1):\n'
    '        bar = int(min(100, float(r.get("pct") or 0) * 3))     # 视觉放大，便于比较\n',
    '    # 流量占比分母 = 本表 TOP10 中所有有速率值的行之和（无速率的行显示 -）\n'
    '    flow_total = sum(float(r.get("rate_mbps") or 0) for r in top)\n'
    '    top_rows = ""\n'
    '    for i, r in enumerate(top, 1):\n'
    '        _fmb = r.get("rate_mbps")\n'
    '        fpct = (_fmb * 100.0 / flow_total) if (flow_total > 0 and _fmb is not None) else None\n'
    '        bar = int(min(100, (fpct or 0) * 3))     # 进度条按流量占比（视觉放大）\n',
    "app.bar")

ap = sub1(ap,
    '            "<td><span class=\'tpbar\'><i style=\'width:%d%%\'></i></span>%s%%</td></tr>"\n'
    '            % (i, who, sw_cell(r), _e(r["ip"]), _e(r["mac"]),\n'
    '               r["sessions"], r["dsts"], _e(r["ports"] or "-"),\n'
    '               _arp_rate_txt(r), bar, r["pct"]))\n',
    '            "<td><span class=\'tpbar\'><i style=\'width:%d%%\'></i></span>%s</td></tr>"\n'
    '            % (i, who, sw_cell(r), _e(r["ip"]), _e(r["mac"]),\n'
    '               r["sessions"], r["dsts"], _e(r["ports"] or "-"),\n'
    '               _arp_rate_txt(r), bar, _arp_pct_txt(r, fpct)))\n',
    "app.cell")

ap = sub1(ap,
    '               "<th style=\'width:7%\'>对外会话</th><th style=\'width:7%\'>目的 IP 数</th>"\n',
    '               "<th style=\'width:7%\' title=\'TOP10 排名依据：防火墙对外活跃会话数\'>对外会话</th>"\n'
    '               "<th style=\'width:7%\'>目的 IP 数</th>"\n',
    "app.th1")

ap = sub1(ap,
    '               "<th style=\'width:11%\'>占比</th></tr></thead><tbody>"\n',
    '               "<th style=\'width:11%\' title=\'按流量（Mb/s）归一化；灰色小字为会话数占比（非流量占比）\'>"\n'
    '               "流量占比</th></tr></thead><tbody>"\n',
    "app.th2")

ap = sub1(ap,
    '            f"「流量」列 = 该 IP 接入交换机端口的实测每秒速率（两轮采集的入向字节差值，"\n'
    '            f"单位 Mb/s）；无线客户端不经过接入端口，显示 -。<br>"\n',
    '            f"「流量」列 = 该 IP 接入交换机端口的实测每秒速率（两轮采集的入向+出向字节差值，"\n'
    '            f"单位 Mb/s）；无线客户端不经过接入端口，显示 -。<br>"\n'
    '            f"「流量占比」按本表有效流量归一化，灰色小字为会话数占比（TOP10 排名依据）；"\n'
    '            f"会话多≠流量大：大量短连接小包会话多但流量小，少量长连接下载会话少但流量大。<br>"\n',
    "app.hint")

with io.open(APP, "w", encoding="utf-8") as f:
    f.write(ap)
print("[OK] app.py patched")

for p in (MT, APP):
    ast.parse(io.open(p, encoding="utf-8").read())
print("[OK] ast.parse both files")
