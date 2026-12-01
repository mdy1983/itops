# -*- coding: utf-8 -*-
"""让「对外流量排名（前 10）」真正按流量（Mb/s）从高到低排序。

采集层：候选池由「会话数前 TOP_N」扩到全部 IP，逐个算 rate_mbps 后按流量降序取 TOP_N
        （流量相同按会话数降序，再按 IP 稳定排序；无速率数据的排最后）。
展示层：对缓存里的 top 再保序一次，旧缓存也能立即按流量降序显示。
文案：note / 表头 / 提示框同步改成「按流量排名」。
"""
import io, os, time, ast

ROOT = os.environ.get("ARP_PATCH_ROOT", "/opt/mon-platform")
MT = os.path.join(ROOT, "mon_traffic.py")
APP = os.path.join(ROOT, "app.py")


def read(p):
    with io.open(p, encoding="utf-8") as f:
        return f.read()


def bak(p):
    b = "%s.bak-arpsort-%d" % (p, int(time.time()))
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

# 1) 候选池：全部 IP（不再只取会话数前 10）
mt = sub1(mt,
    '    for ip, v in ranked[:TOP_N]:\n',
    '    # 候选池取全部会话源 IP：流量大户未必会话多，先算流量再按流量取前 TOP_N\n'
    '    for ip, v in ranked:\n',
    "mt.pool")

# 2) 构建完后按流量降序取前 TOP_N
mt = sub1(mt,
    '        row["rate_mbps"] = _rate\n'
    '        top.append(row)\n'
    '\n'
    '    step("整理拓扑数据…")\n',
    '        row["rate_mbps"] = _rate\n'
    '        top.append(row)\n'
    '\n'
    '    # 「对外流量排名」按实测每秒流量（Mb/s）从高到低；无速率数据排最后，\n'
    '    # 流量相同按会话数降序，再按 IP 稳定排序。\n'
    '    top.sort(key=lambda r: (-(float(r.get("rate_mbps") or 0)),\n'
    '                            -int(r.get("sessions") or 0), str(r.get("ip") or "")))\n'
    '    top = top[:TOP_N]\n'
    '\n'
    '    step("整理拓扑数据…")\n',
    "mt.sort")

# 3) note 文案：排名依据改为流量
mt = sub1(mt,
    '        "note": ("排名口径：防火墙「对外活跃会话数」（内网源 → 公网目的）。"\n'
    '                 "该防火墙型号未开启按 IP 的字节统计，故不显示字节数。"),\n',
    '        "note": ("排名口径：按接入交换机端口实测每秒流量（Mb/s）从高到低取前 %d；"\n'
    '                 "流量相同按对外活跃会话数。该防火墙型号未开启按 IP 的字节统计，"\n'
    '                 "流量由交换机端口计数器计算。") % TOP_N,\n',
    "mt.note")

with io.open(MT, "w", encoding="utf-8") as f:
    f.write(mt)
print("[OK] mon_traffic.py patched")

# ------------------------- app.py -------------------------
ap = read(APP)
bak(APP)

# 1) 展示层保序（兼容旧缓存，刷新页面立即按流量降序）
ap = sub1(ap,
    '    top = data.get("top") or []\n',
    '    top = data.get("top") or []\n'
    '    # 页面侧再保序一次：即使缓存仍是旧口径（按会话数排），也按流量降序展示\n'
    '    top = sorted(top, key=lambda r: (-(float(r.get("rate_mbps") or 0)),\n'
    '                                    -int(r.get("sessions") or 0),\n'
    '                                    str(r.get("ip") or "")))\n',
    "ap.sort")

ap = sub1(ap,
    '    """流量占比（主数字，按 Mb/s 归一化）+ 会话占比（灰色小字，排名依据）。"""\n',
    '    """流量占比（主数字，按 Mb/s 归一化）+ 会话占比（灰色小字）。"""\n',
    "ap.doc")

ap = sub1(ap,
    '               "<th style=\'width:7%\' title=\'TOP10 排名依据：防火墙对外活跃会话数\'>对外会话</th>"\n',
    '               "<th style=\'width:7%\' title=\'对外活跃会话数；流量相同时作为次排序依据\'>对外会话</th>"\n',
    "ap.th")

ap = sub1(ap,
    '               "<th style=\'width:10%\'>流量</th>"\n',
    '               "<th style=\'width:10%\' title=\'本表按此列从高到低排序（Mb/s）\'>流量 ↓</th>"\n',
    "ap.thflow")

ap = sub1(ap,
    '            f"「流量占比」按本表有效流量归一化，灰色小字为会话数占比（TOP10 排名依据）；"\n'
    '            f"会话多≠流量大：大量短连接小包会话多但流量小，少量长连接下载会话少但流量大。<br>"\n',
    '            f"本表按「流量」从高到低排名（前 {mon_traffic.TOP_N}）；「流量占比」按本表有效流量"\n'
    '            f"归一化，灰色小字为会话数占比；会话多≠流量大：大量短连接小包会话多但流量小，"\n'
    '            f"少量长连接下载会话少但流量大。<br>"\n',
    "ap.hint")

with io.open(APP, "w", encoding="utf-8") as f:
    f.write(ap)
print("[OK] app.py patched")

for p in (MT, APP):
    ast.parse(io.open(p, encoding="utf-8").read())
print("[OK] ast.parse both files")
