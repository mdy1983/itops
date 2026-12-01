# -*- coding: utf-8 -*-
"""修正：候选池收窄回「对外活跃会话数前 TOP_N」，仅按流量降序排序。

原因：全量候选会把内网服务器/级联口的转发流量算进榜（出现 1 个会话却 128 Mb/s、
多个 IP 共用一个端口速率完全相同），并非真正的「对外流量」。
"""
import io, os, time, ast

ROOT = os.environ.get("ARP_PATCH_ROOT", "/opt/mon-platform")
MT = os.path.join(ROOT, "mon_traffic.py")
APP = os.path.join(ROOT, "app.py")


def read(p):
    with io.open(p, encoding="utf-8") as f:
        return f.read()


def bak(p):
    b = "%s.bak-arpsort2-%d" % (p, int(time.time()))
    with io.open(b, "w", encoding="utf-8") as f:
        f.write(read(p))
    print("[BAK]", b)


def sub1(src, old, new, tag):
    n = src.count(old)
    assert n == 1, "%s: 期望 1 处，实际 %d" % (tag, n)
    return src.replace(old, new)


mt = read(MT)
bak(MT)

mt = sub1(mt,
    '    # 候选池取全部会话源 IP：流量大户未必会话多，先算流量再按流量取前 TOP_N\n'
    '    for ip, v in ranked:\n',
    '    # 候选池取「对外活跃会话数」前 TOP_N：这些才是真正在访问公网的终端。\n'
    '    # 全量候选会把内网服务器/级联口的转发流量算进榜（多个 IP 共用一个端口速率），\n'
    '    # 出现「1 个会话却 128 Mb/s」这类脏数据。候选确定后再按流量降序展示。\n'
    '    for ip, v in ranked[:TOP_N]:\n',
    "mt.pool")

mt = sub1(mt,
    '        "note": ("排名口径：按接入交换机端口实测每秒流量（Mb/s）从高到低取前 %d；"\n'
    '                 "流量相同按对外活跃会话数。该防火墙型号未开启按 IP 的字节统计，"\n'
    '                 "流量由交换机端口计数器计算。") % TOP_N,\n',
    '        "note": ("排名口径：取防火墙「对外活跃会话数」前 %d 的终端，再按接入交换机端口"\n'
    '                 "实测每秒流量（Mb/s）从高到低排序；流量相同按会话数。该防火墙型号"\n'
    '                 "未开启按 IP 的字节统计，流量由交换机端口计数器计算。") % TOP_N,\n',
    "mt.note")

with io.open(MT, "w", encoding="utf-8") as f:
    f.write(mt)
print("[OK] mon_traffic.py patched")

ap = read(APP)
bak(APP)

ap = sub1(ap,
    '            f"本表按「流量」从高到低排名（前 {mon_traffic.TOP_N}）；「流量占比」按本表有效流量"\n'
    '            f"归一化，灰色小字为会话数占比；会话多≠流量大：大量短连接小包会话多但流量小，"\n'
    '            f"少量长连接下载会话少但流量大。<br>"\n',
    '            f"本表取「对外活跃会话数」前 {mon_traffic.TOP_N} 的终端，按「流量」从高到低排序；"\n'
    '            f"「流量占比」按本表有效流量归一化，灰色小字为会话数占比；"\n'
    '            f"会话多≠流量大：大量短连接小包会话多但流量小，少量长连接下载会话少但流量大。<br>"\n',
    "ap.hint")

with io.open(APP, "w", encoding="utf-8") as f:
    f.write(ap)
print("[OK] app.py patched")

for p in (MT, APP):
    ast.parse(io.open(p, encoding="utf-8").read())
print("[OK] ast.parse both files")
