# -*- coding: utf-8 -*-
"""核查 192.0.2.60 / 192.0.2.29 的 Critical 是否由电池引起。"""
import io, re, subprocess, sys
import paramiko

IPS = ["192.0.2.60", "192.0.2.29"]
PAT = re.compile(r"battery|cmos|perc\s*\d|batt", re.I)

for ip in IPS:
    print("=" * 18, ip, flush=True)
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        c.connect(ip, 22, "root", "YOUR_BMC_PASSWORD", timeout=30,
                  banner_timeout=30, auth_timeout=30)
    except Exception as e:
        print("SSH_FAIL:", repr(e), flush=True)
        continue
    try:
        _, o, e = c.exec_command("racadm getsel", timeout=90)
        out = o.read().decode("utf-8", "replace")
        err = e.read().decode("utf-8", "replace")
    except Exception as e:
        print("GETSEL_FAIL:", repr(e), flush=True)
        c.close()
        continue
    c.close()
    io.open("/tmp/sel_%s.txt" % ip.replace(".", "_"), "w", encoding="utf-8").write(out)
    lines = out.splitlines()
    print("SEL lines:", len(lines), "stderr:", err.strip()[:80], flush=True)

    # 找电池相关事件，带最近的 Date/Time 行
    hits = []
    last_dt = ""
    for ln in lines:
        s = ln.strip()
        if re.search(r"Date/Time|Date\s*:|\d{2}/\d{2}/\d{4}", s) and not PAT.search(s):
            last_dt = s
        if PAT.search(s):
            hits.append((last_dt, s))
    print("battery-related hits:", len(hits), flush=True)
    for dt, desc in hits[-8:]:
        print("  ", dt[:60], "|", desc[:110], flush=True)

    # 当前整机健康汇总（Redfish）
    for path, tag in (("Systems/System.Embedded.1/", "System"),
                      ("Chassis/System.Embedded.1/", "Chassis")):
        p = subprocess.run(
            ["curl", "-k", "-s", "--max-time", "20", "-u", "root:YOUR_BMC_PASSWORD",
             "https://%s/redfish/v1/%s" % (ip, path)],
            capture_output=True, text=True)
        hs = re.findall(r'"(?:Health|HealthRollup)"\s*:\s*"([^"]+)"', p.stdout)
        print(tag, "health:", hs[:4], flush=True)
print("DONE", flush=True)
