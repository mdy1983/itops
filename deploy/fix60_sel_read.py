# -*- coding: utf-8 -*-
"""只读：读取 192.0.2.60 (sby-db-01 R740) iDRAC 的 SEL 与系统健康，
确认锁死 Critical 汇总的是否为旧硬盘事件。保存 SEL 到 161.200。"""
import paramiko, time, sys

HOST, USER, PWD = "192.0.2.60", "root", "YOUR_BMC_PASSWORD"
c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
try:
    c.connect(HOST, 22, username=USER, password=PWD,
              timeout=30, banner_timeout=30, auth_timeout=30)
except Exception as e:
    print("CONN_FAIL:", repr(e), flush=True); sys.exit(1)
print("CONNECT_OK", flush=True)

def run(cmd, t=90):
    i, o, e = c.exec_command(cmd, timeout=t)
    out = o.read().decode("utf-8", "replace"); err = e.read().decode("utf-8", "replace")
    if err.strip(): print("[err]", err.strip(), flush=True)
    return out

sel = run("racadm getsel")
ts = int(time.time())
open("/tmp/60_sel_%d.txt" % ts, "w").write(sel)
print("SEL saved -> /tmp/60_sel_%d.txt (共 %d 行)" % (ts, len(sel.splitlines())), flush=True)
print("\n=== SEL 中的 Critical/故障相关条目 ===", flush=True)
hit = 0
for ln in sel.splitlines():
    low = ln.lower()
    if any(k in low for k in ("critical", "failure", "failed", "predictive", "degraded", "rebuild", "inserted", "removed", "error")):
        print("SEL>", ln, flush=True); hit += 1
print("命中条目数:", hit, flush=True)

print("\n=== 系统/机箱健康(getsysinfo) ===", flush=True)
info = run("racadm getsysinfo")
for ln in info.splitlines():
    if any(k in ln for k in ("Health", "System Model", "Service Tag", "iDRAC", "Power Status", "System.Health", "Chassis")):
        print("INFO>", ln, flush=True)
c.close()
print("DONE", flush=True)
