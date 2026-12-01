#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""H3C 网络设备 SNMP 采集器（Prometheus Exporter）
- 后台线程按 INTERVAL 轮询全部设备，缓存快照
- HTTP /metrics 输出 Prometheus 文本格式
- 依赖：系统 net-snmp 的 snmpbulkwalk
"""
import os
import re
import json
import time
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
CONF = os.environ.get("DEVICES_CONF", os.path.join(BASE, "..", "conf", "devices.json"))
INTERVAL = int(os.environ.get("POLL_INTERVAL", "60"))
PORT = int(os.environ.get("EXPORTER_PORT", "9116"))
TIMEOUT = int(os.environ.get("SNMP_TIMEOUT", "5"))
RETRIES = int(os.environ.get("SNMP_RETRIES", "2"))
# 单次 snmpbulkwalk 的**总**耗时上限（秒）。
#
# 历史坑：这个上限原先写死成 TIMEOUT*(RETRIES+1)+6 = 12s，而它其实是
# 「每个 SNMP 包的应答超时」，两者不是一个量纲。结果：19 台交换机 × 5 个
# MIB 子树 = 95 次走查被平铺进一个 16 并发的池子，同一台交换机的 5 次走查
# 同时压在同一颗 SNMP agent 上 → 大表（h3c_entity 2000+ 行、iftable 1200+ 行）
# 被挤到 15s 以上，12s 上限一到就被 subprocess 掐断，那台设备这一轮的
# CPU/内存/温度/端口指标**整组丢失**（Prometheus 里没有该 ip 的序列）。
# 实测 54/95 次走查超时，19 台交换机里只有 6 台有指标 —— 网页上就表现为
# 「大部分交换机没有图」。
#
# 现在改成：每台设备一个线程、**设备内各子树串行**（不再自我争抢），
# 设备之间并行；总超时独立成 WALK_TIMEOUT，给足大表走完的时间。
WALK_TIMEOUT = int(os.environ.get("WALK_TIMEOUT", "45"))
# getbulk max-repetitions（0 = 不加 -Cr，用 net-snmp 默认值）
MAX_REPS = int(os.environ.get("SNMP_MAX_REPS", "25"))
# 设备级并发数（每台设备占 1 个线程，内部子树串行）
WORKERS = int(os.environ.get("WORKERS", "24"))
# 连续采集失败多少轮才把设备判为 down（抗 SNMP 瞬时抖动）。
# 单次 snmpbulkwalk 超时 / 网络抖动不该让 h3c_device_up 立刻变 0，
# 否则 Prometheus 规则 `== 0 for 2m` 会把一次抖动放大成 critical 告警。
# 60s 采集周期 × 3 轮 = 真故障最多延迟 2 分钟判定，换掉整批假告警。
FAIL_GRACE = int(os.environ.get("SNMP_FAIL_GRACE", "3"))
# ip -> {"up": 0/1, "fails": 连续失败轮数}；内存态，进程重启后重新计数
LAST_UP = {}
# ip -> 上次成功读到的 sysName。失败时沿用，保证 hostname 这个 label 的**值**
# 不随采集成败变化（label 值一变，Prometheus 就是另一条序列）。
LAST_HOSTNAME = {}

WALKS = {
    "system": "203.0.113.1.2.1.1",
    "iftable": "203.0.113.1.203.0.113.2.1",
    "ifxtable": "203.0.113.1.203.0.113.1.1.1",
    "h3c_entity": "203.0.113.1.4.1.25506.203.0.113.1.1.1",
    "ent_physical": "203.0.113.1.203.0.113.1.1.1.1",
}

VAL_RE = re.compile(r"^\.?([\d\.]+)\s*=\s*(.+)$")


def load_conf():
    with open(CONF, encoding="utf-8") as f:
        return json.load(f)


def snmp_walk(ip, oid, community):
    cmd = ["snmpbulkwalk", "-v2c", "-c", community, "-On", "-Oe",
           "-t", str(TIMEOUT), "-r", str(RETRIES), "-Cc"]
    # -Cr<num>：单次 getbulk 请求的最大 varbind 数。H3C 默认 10，
    # 大表（h3c_entity 2000+ 行）要 200+ 个来回，提到 25 可显著缩短走查耗时。
    if MAX_REPS > 0:
        cmd.append("-Cr%d" % MAX_REPS)
    cmd += [ip, oid]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=WALK_TIMEOUT)
        if p.returncode != 0:
            return None
        return p.stdout
    except Exception:
        return None


def parse(out):
    d = {}
    if not out:
        return d
    for line in out.splitlines():
        line = line.strip()
        m = VAL_RE.match(line)
        if not m:
            continue
        d[m.group(1)] = m.group(2).strip()
    return d


def as_int(v):
    if v is None:
        return None
    v = v.strip()
    if v.startswith("Timeticks:"):
        m = re.search(r"\((\d+)\)", v)
        return int(m.group(1)) if m else None
    if v.startswith("No Such") or v.startswith("No more"):
        return None
    if ":" in v:
        v = v.split(":", 1)[1].strip()
    v = v.strip('"')
    try:
        return int(v)
    except Exception:
        return None


def as_str(v):
    if v is None:
        return ""
    if v.startswith("STRING:"):
        return v.split(":", 1)[1].strip().strip('"')
    if v.startswith("Hex-STRING:"):
        return ""
    return ""


def esc(s):
    return str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


STATE = {"text": "# h3c exporter warming up\n", "ts": 0, "devices_up": 0, "devices_total": 0}
LOCK = threading.Lock()


def collect_one_device(dev, community):
    """单台设备的所有子树**串行**走查。

    关键：同一台设备的多个 snmpbulkwalk 不能并发 —— 它们压在同一颗
    SNMP agent 上互相拖慢（实测大表从 4s 被拖到 15s+），导致被
    subprocess 超时掐断、该设备指标整组丢失。设备之间仍然并行。
    """
    ip = dev["ip"]
    out = {}
    # 先探活：system 子树取不到 sysUpTime 说明设备不可达，
    # 后续子树不用再等（省掉整轮超时，也让「离线」判定更快）。
    # 这棵子树同时是**响应时间**的测量点：它的大小固定（8 个 OID），
    # 各设备的耗时可直接横向比较，反映设备 SNMP agent 的忙闲程度。
    t0 = time.time()
    sysd = parse(snmp_walk(ip, WALKS["system"], community))
    out["system"] = sysd
    if not sysd:
        return out
    out["resp_ms"] = (time.time() - t0) * 1000.0
    for name in ("iftable", "ifxtable", "h3c_entity", "ent_physical"):
        out[name] = parse(snmp_walk(ip, WALKS[name], community))
    return out


def collect(conf):
    community = conf.get("community", "public")
    devices = conf["devices"]
    pool = ThreadPoolExecutor(max_workers=WORKERS)
    t0 = time.time()
    results = {}
    tasks = {pool.submit(collect_one_device, dev, community): dev["ip"] for dev in devices}
    for fut, ip in tasks.items():
        try:
            results[ip] = fut.result()
        except Exception:
            results[ip] = {}
    pool.shutdown(wait=True)
    return results, time.time() - t0


def build_metrics(conf, results, dur):
    devices = conf["devices"]
    L = []
    up_count = 0

    L.append("# HELP h3c_device_up SNMP reachability of H3C device (1=up)")
    L.append("# TYPE h3c_device_up gauge")
    L.append("# HELP h3c_uptime_seconds Device sysUpTime in seconds")
    L.append("# TYPE h3c_uptime_seconds gauge")
    L.append("# HELP h3c_if_oper_status Interface operational status (1=up,2=down,3=testing,4=unknown,5=dormant,6=notPresent,7=lowerLayerDown)")
    L.append("# TYPE h3c_if_oper_status gauge")
    L.append("# HELP h3c_if_admin_status Interface admin status (1=up,2=down,3=testing)")
    L.append("# TYPE h3c_if_admin_status gauge")
    L.append("# HELP h3c_if_speed_mbps Interface speed Mbps")
    L.append("# TYPE h3c_if_speed_mbps gauge")
    L.append("# HELP h3c_if_in_octets_total Interface inbound octets")
    L.append("# TYPE h3c_if_in_octets_total counter")
    L.append("# HELP h3c_if_out_octets_total Interface outbound octets")
    L.append("# TYPE h3c_if_out_octets_total counter")
    L.append("# HELP h3c_if_in_errors_total Interface inbound errors")
    L.append("# TYPE h3c_if_in_errors_total counter")
    L.append("# HELP h3c_if_out_errors_total Interface outbound errors")
    L.append("# TYPE h3c_if_out_errors_total counter")
    L.append("# HELP h3c_if_in_discards_total Interface inbound discards")
    L.append("# TYPE h3c_if_in_discards_total counter")
    L.append("# HELP h3c_if_out_discards_total Interface outbound discards")
    L.append("# TYPE h3c_if_out_discards_total counter")
    L.append("# HELP h3c_if_info Interface meta info")
    L.append("# TYPE h3c_if_info gauge")
    L.append("# HELP h3c_cpu_usage_percent CPU usage percent")
    L.append("# TYPE h3c_cpu_usage_percent gauge")
    L.append("# HELP h3c_mem_usage_percent Memory usage percent")
    L.append("# TYPE h3c_mem_usage_percent gauge")
    L.append("# HELP h3c_temperature_celsius Board temperature celsius")
    L.append("# TYPE h3c_temperature_celsius gauge")
    L.append("# HELP h3c_collect_success Device collection success (1=ok)")
    L.append("# TYPE h3c_collect_success gauge")
    L.append("# HELP h3c_response_time_ms SNMP response time of device in milliseconds")
    L.append("# TYPE h3c_response_time_ms gauge")
    L.append("# HELP h3c_collect_duration_seconds Total collection cycle duration")
    L.append("# TYPE h3c_collect_duration_seconds gauge")

    for dev in devices:
        ip = dev["ip"]
        d = results.get(ip, {})
        sysd = d.get("system", {})
        model = esc(dev.get("model", ""))
        role = esc(dev.get("role", ""))
        loc = esc(dev.get("location", ""))
        base = f'ip="{ip}",model="{model}",role="{role}",location="{loc}"'

        uptime = as_int(sysd.get("203.0.113.1.203.0.113.3.0"))
        # label 必须恒定：采集失败时 sysName 取不到，hostname 为空字符串，
        # Prometheus 会丢弃空 label → 同一设备裂成「无 hostname / 有 hostname」
        # 两组序列，旧序列停在 0 时会被 `for 2m` 规则误命中（本次误报的放大器）。
        hostname = (as_str(sysd.get("203.0.113.1.203.0.113.5.0"))
                    or LAST_HOSTNAME.get(ip) or dev.get("hostname") or ip)
        LAST_HOSTNAME[ip] = hostname
        raw_ok = 1 if uptime is not None else 0
        # 抗抖：连续 FAIL_GRACE 轮都取不到 sysUpTime 才真判 down；
        # 期间保持上一轮状态，避免一次 walk 超时就把整批设备报成离线。
        st = LAST_UP.setdefault(ip, {"up": 1, "fails": 0})
        if raw_ok:
            st["up"], st["fails"] = 1, 0
        else:
            st["fails"] += 1
            if st["fails"] >= FAIL_GRACE:
                st["up"] = 0
        ok = st["up"]
        if ok:
            up_count += 1
        L.append(f'h3c_device_up{{{base},hostname="{esc(hostname)}"}} {ok}')
        # collect_success 仍反映「本轮采集是否成功」，不受抗抖影响
        L.append(f'h3c_collect_success{{{base}}} {raw_ok}')
        # 响应时间：system 子树（固定 8 个 OID）一次往返的耗时。
        # 设备不可达时没有「响应」可言，故不输出该指标（Prometheus 侧自然断档）。
        resp_ms = d.get("resp_ms")
        if resp_ms is not None:
            L.append(f'h3c_response_time_ms{{{base},hostname="{esc(hostname)}"}} {resp_ms:.1f}')
        if uptime is not None:
            L.append(f'h3c_uptime_seconds{{{base}}} {uptime / 100.0}')

        ifx = d.get("ifxtable", {})
        ift = d.get("iftable", {})

        idxs = set()
        for oid in ift:
            m = re.match(r"1\.3\.6\.1\.2\.1\.2\.2\.1\.\d+\.(\d+)$", oid)
            if m:
                idxs.add(m.group(1))
        for oid in ifx:
            m = re.match(r"1\.3\.6\.1\.2\.1\.31\.1\.1\.1\.\d+\.(\d+)$", oid)
            if m:
                idxs.add(m.group(1))

        for i in sorted(idxs, key=lambda x: int(x)):
            name = as_str(ifx.get(f"203.0.113.1.203.0.113.1.1.1.1.{i}")) or as_str(ift.get(f"203.0.113.1.203.0.113.2.1.2.{i}")) or f"if{i}"
            alias = as_str(ifx.get(f"203.0.113.1.203.0.113.1.1.1.18.{i}"))
            descr = as_str(ift.get(f"203.0.113.1.203.0.113.2.1.2.{i}"))
            lbl = f'ip="{ip}",ifname="{esc(name)}",ifindex="{i}"'
            oper = as_int(ift.get(f"203.0.113.1.203.0.113.2.1.8.{i}"))
            if oper is not None:
                L.append(f"h3c_if_oper_status{{{lbl}}} {oper}")
            adm = as_int(ift.get(f"203.0.113.1.203.0.113.2.1.7.{i}"))
            if adm is not None:
                L.append(f"h3c_if_admin_status{{{lbl}}} {adm}")
            hs = as_int(ifx.get(f"203.0.113.1.203.0.113.1.1.1.15.{i}"))
            if hs is None:
                sp = as_int(ift.get(f"203.0.113.1.203.0.113.2.1.5.{i}"))
                hs = (sp / 1e6) if sp else None
            if hs is not None:
                L.append(f"h3c_if_speed_mbps{{{lbl}}} {hs}")
            # 只使用 64 位 HC 计数器。
            # 注意：不可回落到 32 位 ifInOctets/ifOutOctets —— 32 位计数器会回绕，
            # 且与 64 位计数器混在同一条序列里会让 rate() 误判为计数器重置，产生虚假流量尖峰。
            v = as_int(ifx.get(f"203.0.113.1.203.0.113.1.1.1.6.{i}"))
            if v is not None:
                L.append(f"h3c_if_in_octets_total{{{lbl}}} {v}")
            v = as_int(ifx.get(f"203.0.113.1.203.0.113.1.1.1.10.{i}"))
            if v is not None:
                L.append(f"h3c_if_out_octets_total{{{lbl}}} {v}")
            v = as_int(ift.get(f"203.0.113.1.203.0.113.2.1.14.{i}"))
            if v is not None:
                L.append(f"h3c_if_in_errors_total{{{lbl}}} {v}")
            v = as_int(ift.get(f"203.0.113.1.203.0.113.2.1.20.{i}"))
            if v is not None:
                L.append(f"h3c_if_out_errors_total{{{lbl}}} {v}")
            v = as_int(ift.get(f"203.0.113.1.203.0.113.2.1.13.{i}"))
            if v is not None:
                L.append(f"h3c_if_in_discards_total{{{lbl}}} {v}")
            v = as_int(ift.get(f"203.0.113.1.203.0.113.2.1.19.{i}"))
            if v is not None:
                L.append(f"h3c_if_out_discards_total{{{lbl}}} {v}")
            L.append(f'h3c_if_info{{{lbl},alias="{esc(alias)}",descr="{esc(descr)}"}} 1')

        ent = d.get("ent_physical", {})
        entname = {}
        for oid, v in ent.items():
            m = re.match(r"1\.3\.6\.1\.2\.1\.47\.1\.1\.1\.1\.7\.(\d+)$", oid)
            if m:
                entname[m.group(1)] = as_str(v)

        h3c = d.get("h3c_entity", {})
        eidxs = set()
        for oid in h3c:
            m = re.match(r"1\.3\.6\.1\.4\.1\.25506\.2\.6\.1\.1\.1\.1\.\d+\.(\d+)$", oid)
            if m:
                eidxs.add(m.group(1))
        max_cpu = max_mem = max_temp = None
        for idx in sorted(eidxs, key=lambda x: int(x)):
            # col6=CPU%  col8=Mem%  col12=温度℃(65535为无效哨兵)
            c = as_int(h3c.get(f"203.0.113.1.4.1.25506.203.0.113.1.1.1.6.{idx}"))
            m2 = as_int(h3c.get(f"203.0.113.1.4.1.25506.203.0.113.1.1.1.8.{idx}"))
            tp = as_int(h3c.get(f"203.0.113.1.4.1.25506.203.0.113.1.1.1.12.{idx}"))
            en = esc(entname.get(idx) or f"entity{idx}")
            # ⚠ 实体级序列必须带上 model/role/location，与设备级聚合序列用同一套 label。
            # Prometheus 规则是 `max by (ip, role, model, location)`：实体级序列若缺这三个
            # label，就会被归到一个 role/model/location 全空的分组里，与设备级聚合序列
            # 分成**两组** → 同一台设备同一指标触发两条告警（历史上就存在的重复告警根因；
            # 指标补全后设备变多，重复条数也跟着放大）。补齐后两组合一，每台设备一条。
            elbl = f'{base},entity="{en}",entity_index="{idx}"'
            if c is not None and 0 <= c <= 100:
                max_cpu = c if max_cpu is None else max(max_cpu, c)
                if c > 0:
                    L.append(f"h3c_cpu_usage_percent{{{elbl}}} {c}")
            if m2 is not None and 0 <= m2 <= 100:
                max_mem = m2 if max_mem is None else max(max_mem, m2)
                if m2 > 0:
                    L.append(f"h3c_mem_usage_percent{{{elbl}}} {m2}")
            if tp is not None and 0 < tp < 200:
                max_temp = tp if max_temp is None else max(max_temp, tp)
                L.append(f"h3c_temperature_celsius{{{elbl}}} {tp}")

        # 设备级聚合（不带 entity 标签），保证曲线连续、告警与报表稳定
        if max_cpu is not None:
            L.append(f"h3c_cpu_usage_percent{{{base}}} {max_cpu}")
        if max_mem is not None:
            L.append(f"h3c_mem_usage_percent{{{base}}} {max_mem}")
        if max_temp is not None:
            L.append(f"h3c_temperature_celsius{{{base}}} {max_temp}")

    L.append(f"h3c_collect_duration_seconds {dur:.3f}")
    return "\n".join(L) + "\n", up_count, len(devices)


def loop():
    conf = load_conf()
    while True:
        try:
            results, dur = collect(conf)
            text, up, total = build_metrics(conf, results, dur)
            with LOCK:
                STATE["text"] = text
                STATE["ts"] = time.time()
                STATE["devices_up"] = up
                STATE["devices_total"] = total
        except Exception as e:
            with LOCK:
                STATE["text"] = f"# h3c exporter error: {e}\n"
        time.sleep(INTERVAL)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/metrics"):
            with LOCK:
                body = STATE["text"].encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/health":
            with LOCK:
                up, total, ts = STATE["devices_up"], STATE["devices_total"], STATE["ts"]
            b = json.dumps({"devices_up": up, "devices_total": total,
                            "last_collect": ts, "age": round(time.time() - ts, 1)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b)
        else:
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"H3C SNMP Exporter\n/metrics  /health\n")


if __name__ == "__main__":
    t = threading.Thread(target=loop, daemon=True)
    t.start()
    time.sleep(1)
    print(f"h3c_exporter listening on 203.0.113.0:{PORT}, interval={INTERVAL}s")
    ThreadingHTTPServer(("203.0.113.0", PORT), Handler).serve_forever()
